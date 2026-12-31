"""Forms for the catalog UI (PLAN S8). Writes happen in the services, not here."""

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.forms.models import ModelChoiceIterator
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html

from inventory import attributes as attribute_rules
from inventory.csvio import MAX_CELL_CHARS, format_price
from inventory.labels import location_paths, unit_names
from inventory.models import (
    AttributeDefinition,
    Category,
    Location,
    PartType,
    StockItem,
)
from inventory.services.catalog import CatalogError, converts
from inventory.services.stock import MAX_CONTAINERS, StockError
from inventory.units import (
    UNIT_CHOICES,
    UNIT_GROUPS,
    UNITS,
    format_amount,
    format_quantity,
    parse_quantity,
    unit_choices,
    unit_options,
)

ATTR_PREFIX = "attr_"
MICROS = Decimal(1_000_000)
PATH_SEPARATOR = " > "

# What a service write may raise for bad input; views turn these into form errors.
SERVICE_ERRORS = (CatalogError, StockError, ValidationError)


class _PathChoices(ModelChoiceIterator):
    """Options labelled with the full path of names, sorted by it, from one extra query."""

    def __iter__(self):
        names = dict(Location.objects.values_list("pk", "name"))
        labels = {
            loc.pk: PATH_SEPARATOR.join(
                names[int(i)] for i in loc.path.strip("/").split("/") if int(i) in names
            )
            for loc in self.queryset
        }
        self.field.labels = labels
        if self.field.empty_label is not None:
            yield "", self.field.empty_label
        for loc in sorted(self.queryset, key=lambda loc: labels[loc.pk].casefold()):
            yield self.choice(loc)


class LocationChoiceField(forms.ModelChoiceField):
    iterator = _PathChoices
    labels: dict[int, str] = {}

    def label_from_instance(self, obj: Location) -> str:
        return self.labels.get(obj.pk, obj.name)


class AmountInput(forms.TextInput):
    """A text input with a dropdown beside it for the unit the amount is typed in,
    posted as `<name>_unit`. The value is the text, or (text, unit) once a unit is posted.
    """

    unit: str | None = None  # the part's; the dropdown offers others of its kind
    # The part is chosen in the same form: always keep a place to swap the dropdown into.
    swappable = False

    def value_from_datadict(self, data, files, name):
        text, unit = data.get(name), data.get(f"{name}_unit")
        return text if unit is None else (text, unit)

    def render(self, name, value, attrs=None, renderer=None):
        text, selected = value if isinstance(value, tuple) else (value, None)
        attrs = {**(attrs or {}), "class": "min-w-0 flex-1"}
        field = super().render(name, text, attrs, renderer)
        context = {"unit": self.unit, "selected": selected, "name": f"{name}_unit"}
        select = render_to_string(
            "inventory/_unit_select.html", {**context, "id": f"{attrs['id']}_unit"}
        )
        if not self.swappable and not unit_choices(self.unit, selected):
            return field
        return format_html(
            '<span class="hw-input-unit">{}<span class="contents" id="{}_unit_slot">{}</span></span>',
            field,
            attrs["id"],
            select,
        )


def chosen_row(queryset, value):
    """The row whose id was submitted, or None for anything that is not an id."""
    text = str(value or "")
    if text.isdecimal() and len(text) <= 18:  # what the database can hold
        return queryset.filter(pk=text).first()
    return None


def kept_unit(data, name: str, unit: str | None) -> str | None:
    """The unit to keep selected, from the field `name`, when its part changes: the one
    already chosen if an amount is typed or the new part's `unit` has it too."""
    chosen = data.get(name)
    typed = data.get(name.removesuffix("_unit"), "").strip()
    return chosen if typed or chosen in dict(unit_options(unit)) else None


def unit_swap(name: str, slot: str) -> dict[str, str]:
    """htmx attributes for the select that picks the part (or unit) of an amount field
    named `name`: fetch that field's unit dropdown into `#<slot>`."""
    return {
        "hx-get": f"{reverse('inventory:unit_select')}?name={name}_unit",
        "hx-trigger": "change",
        "hx-target": f"#{slot}",
        "hx-include": f"[name='{name}'], [name='{name}_unit']",
        "hx-swap": "innerHTML",
        "hx-sync": "this:replace",
    }


class AmountField(forms.CharField):
    """Amount text with its unit dropdown; cleans to the text and notes the unit."""

    widget = AmountInput
    typed_unit: str | None = None

    @property
    def unit(self) -> str | None:
        return self.widget.unit

    @unit.setter
    def unit(self, unit: str | None) -> None:
        self.widget.unit = unit

    def clean(self, value) -> str:
        if isinstance(value, tuple):
            value, self.typed_unit = value
        return super().clean(value)


class QuantityField(AmountField):
    """An amount cleaned to integer base units with the part's unit."""

    current: int | None = None  # the stored amount the value may be restating

    def __init__(
        self, *, unit: str | None = None, allow_negative: bool = False, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.unit = unit
        self.allow_negative = allow_negative

    def clean(self, value) -> int | None:
        text = super().clean(value)
        if text in self.empty_values:
            return None
        if self.unit is None:
            raise ValidationError("Choose a valid unit first.")
        try:
            return parse_quantity(
                text,
                self.unit,
                allow_negative=self.allow_negative,
                typed_unit=self.typed_unit,
                current=self.current,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from None


def row_amount(item: StockItem, part: PartType) -> str:
    """What a stock row holds, "10 of 24 fl oz" where it has a full amount."""
    if item.initial_quantity is None:
        return format_amount(item.quantity, part.unit)
    full = format_amount(item.initial_quantity, part.unit)
    return f"{format_quantity(item.quantity, part.unit)} of {full}"


def container_text(item: StockItem, part: PartType, where: str) -> str:
    """One container in a dropdown, led by the code on its label."""
    where += f" ({item.label})" if item.label else ""
    return f"{item.code} · {row_amount(item, part)} · {where}"


class CatalogForm(forms.Form):
    def add_service_error(self, exc: Exception) -> None:
        """Show a refused service write as form errors; nothing was persisted."""
        if isinstance(exc, ValidationError) and hasattr(exc, "error_dict"):
            for key, messages in exc.message_dict.items():
                name = next(
                    (n for n in (key, ATTR_PREFIX + key) if n in self.fields), None
                )
                self.add_error(name, messages)
        elif isinstance(exc, ValidationError):
            self.add_error(None, exc.messages)
        elif isinstance(exc, SERVICE_ERRORS):
            self.add_error(None, str(exc))
        else:
            raise exc


class PartTypeForm(CatalogForm):
    name = forms.CharField(max_length=200)
    unit = forms.ChoiceField(choices=UNIT_CHOICES)
    mark = forms.ChoiceField(
        required=False,
        choices=[("", "Package (no mark)"), *PartType.Mark.choices],
        label="Part mark",
        help_text="Shown where the part has no photo.",
    )
    tracked_individually = forms.BooleanField(
        required=False, label="Track each item individually"
    )
    container = forms.CharField(
        required=False,
        max_length=50,
        label="Container name",
        help_text="Such as bottle, if it is bought by the container.",
    )
    container_size = QuantityField(
        required=False,
        label="Default size",
        help_text="What a full one holds. Each is then tracked individually.",
    )
    is_tool = forms.BooleanField(
        required=False,
        label="Tool",
        help_text="Kept, not used up. Counted in pcs and listed under Tools.",
    )
    min_stock = QuantityField(required=False, label="Minimum stock")
    price = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=15,
        decimal_places=6,
        label="Price per unit",
    )
    supplier_url = forms.URLField(
        required=False, max_length=500, assume_scheme="https", label="Supplier URL"
    )
    notes = forms.CharField(
        required=False,
        max_length=MAX_CELL_CHARS,  # longer notes could not be imported again
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(
        self,
        category: Category,
        *args,
        part: PartType | None = None,
        **kwargs,
    ) -> None:
        if part is not None:
            kwargs.setdefault("initial", self._initial(part))
        super().__init__(*args, **kwargs)
        self.category = category
        self.part = part
        self.attribute_names: list[str] = []
        for defn in category.attribute_definitions.all():
            name = ATTR_PREFIX + defn.key
            self.fields[name] = self._attribute_field(defn)
            self.attribute_names.append(name)
            if part is not None and defn.key in part.attributes:
                self.initial.setdefault(name, part.attributes[defn.key])
        if part is not None:
            self._lock(part)
        for name in ("min_stock", "container_size"):
            field = self.fields[name]
            field.unit = self["unit"].value()
            field.current = None if part is None else getattr(part, name)
            field.widget.swappable = True
        self.fields["unit"].widget.attrs |= unit_swap(
            "min_stock", "id_min_stock_unit_slot"
        )
        # The select can drive only one swap itself: the size follows its change.
        swap = unit_swap("container_size", "id_container_size_unit_slot")
        self.fields["container_size"].widget.attrs |= swap | {
            "hx-trigger": "change from:#id_unit",
            "hx-include": f"#id_unit, {swap['hx-include']}",
            "oninput": "const box = document.getElementById('id_tracked_individually');"
            " if (this.value && !box.disabled) box.checked = true",
        }

    def _lock(self, part: PartType) -> None:
        """What the service refuses to change on a part in use."""
        stocked = part.stock_items.exists()
        if stocked:
            self.fields["tracked_individually"].disabled = True
        if not (stocked or part.project_lines.exists() or part.job_supplies.exists()):
            return
        unit = self.fields["unit"]
        if not unit_options(part.unit):
            unit.disabled = True
            return
        kind = next(k for k, units in UNIT_GROUPS.items() if part.unit in units)
        unit.choices = [group for group in UNIT_CHOICES if group[0] == kind]
        unit.help_text = f"Only {kind.lower()} units: the numbers are converted."

    def converting(self) -> bool:
        """Whether saving converts the part's amounts (call after `is_valid()`)."""
        return self.part is not None and converts(self.part, self.cleaned_data["unit"])

    def _edited(self, name: str) -> bool:
        value = self[name].value()
        text, typed = value if isinstance(value, tuple) else (value, None)
        return (text or "").strip() != (self.initial[name] or "") or typed not in (
            None,
            self.part.unit,
        )

    @staticmethod
    def _initial(part: PartType) -> dict:
        min_stock = part.min_stock
        size = part.container_size
        price = part.price_micros
        return {
            "name": part.name,
            "unit": part.unit,
            "mark": part.mark,
            "tracked_individually": part.tracked_individually,
            "container": part.container,
            "container_size": None
            if size is None
            else format_quantity(size, part.unit),
            "is_tool": part.is_tool,
            "min_stock": None
            if min_stock is None
            else format_quantity(min_stock, part.unit),
            "price": None if price is None else format_price(price),
            "supplier_url": part.supplier_url,
            "notes": part.notes,
        }

    @staticmethod
    def _attribute_field(defn: AttributeDefinition) -> forms.Field:
        kwargs = {"label": defn.label, "required": False}
        if defn.type == AttributeDefinition.Type.CHOICE:
            return forms.ChoiceField(
                choices=[("", "---------"), *((c, c) for c in defn.choices)], **kwargs
            )
        if defn.type == AttributeDefinition.Type.BOOL:
            return forms.BooleanField(**kwargs)
        return forms.CharField(max_length=200, **kwargs)

    def clean_unit(self) -> str:
        unit = self.cleaned_data["unit"]
        for name in ("min_stock", "container_size"):  # both declared after unit
            field = self.fields[name]
            if (
                self.part is not None
                and converts(self.part, unit)
                and not self._edited(name)
            ):
                # Left in the old unit: the service converts the stored amount itself.
                field.unit = self.part.unit
            else:
                field.unit = unit
                if self.part is not None and unit != self.part.unit:
                    field.current = None  # it is an amount of the old unit
        return unit

    def clean_container_size(self) -> int | None:
        size = self.cleaned_data["container_size"]
        if size == 0:
            raise ValidationError("Enter a size above zero.")
        return size

    def clean(self) -> dict:
        cleaned = super().clean()
        raw = {
            name.removeprefix(ATTR_PREFIX): cleaned[name]
            for name in self.attribute_names
            if name in cleaned
        }
        try:
            cleaned["attributes"] = attribute_rules.validate(self.category, raw)
        except ValidationError as exc:
            self.add_service_error(exc)
        price = cleaned.get("price")
        cleaned["price_micros"] = None if price is None else int(price * MICROS)
        sized = cleaned.get("container_size") is not None
        if sized and not self.fields["tracked_individually"].disabled:
            cleaned["tracked_individually"] = True
        return cleaned

    def attribute_fields(self) -> list[forms.BoundField]:
        return [self[name] for name in self.attribute_names]

    def main_fields(self) -> list[forms.BoundField]:
        return [f for f in self if f.name not in self.attribute_names]

    def service_fields(self) -> dict:
        """The cleaned values the part services take (call after `is_valid()`)."""
        data = self.cleaned_data
        fields = {
            "name": data["name"],
            "unit": data["unit"],
            "mark": data["mark"],
            "tracked_individually": data["tracked_individually"],
            "container": data["container"],
            "container_size": data["container_size"],
            "is_tool": data["is_tool"],
            "attributes": data["attributes"],
            "min_stock": data["min_stock"],
            "supplier_url": data["supplier_url"] or None,
            "price_micros": data["price_micros"],
            "notes": data["notes"],
        }
        if self.converting():
            # Prefilled figures are in the old unit; only edited ones are in the new.
            for name in ("min_stock", "container_size"):
                if not self._edited(name):
                    del fields[name]
            if fields["price_micros"] == self.part.price_micros:
                del fields["price_micros"]
        return fields


class CategoryForm(CatalogForm):
    name = forms.CharField(max_length=100)
    description = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 2})
    )


class AttributeForm(CatalogForm):
    key = forms.SlugField(
        max_length=50,
        help_text="Identifier, fixed once created (letters, digits, - _).",
    )
    label = forms.CharField(max_length=100)
    type = forms.ChoiceField(choices=AttributeDefinition.Type.choices)
    choices = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="One choice per line (choice type only).",
    )
    required = forms.BooleanField(required=False)

    def __init__(
        self, *args, editing: AttributeDefinition | None = None, **kwargs
    ) -> None:
        if editing is not None:
            kwargs.setdefault(
                "initial",
                {
                    "label": editing.label,
                    "type": editing.type,
                    "choices": "\n".join(editing.choices),
                    "required": editing.required,
                },
            )
        super().__init__(*args, **kwargs)
        if editing is not None:
            del self.fields["key"]  # the key never changes

    def clean_choices(self) -> list[str]:
        lines = (line.strip() for line in self.cleaned_data["choices"].splitlines())
        return [line for line in lines if line]


class ReceiveForm(CatalogForm):
    location = LocationChoiceField(queryset=Location.objects.all())
    count = forms.IntegerField(min_value=1, max_value=MAX_CONTAINERS, initial=1)
    size = QuantityField(label="Size of each")
    quantity = QuantityField()
    label = forms.CharField(required=False, max_length=200, help_text="Serial or note")
    initial_quantity = QuantityField(required=False, label="Full amount (new spool)")

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if part.container_size is not None:
            del self.fields["quantity"], self.fields["initial_quantity"]
            self.fields["count"].label = f"How many {part.container_word(2)}"
            size = self.fields["size"]
            size.unit, size.current = part.unit, part.container_size
            size.initial = format_quantity(part.container_size, part.unit)
            return
        del self.fields["count"], self.fields["size"]
        self.fields["quantity"].unit = part.unit
        if part.tracked_individually and not part.is_tool:
            self.fields["initial_quantity"].unit = part.unit
        else:
            del self.fields["initial_quantity"]


class _ItemForm(CatalogForm):
    """A stock write on one chosen row; `amount` names the field holding its quantity."""

    amount: str

    item = forms.ModelChoiceField(queryset=Location.objects.none(), label="Stock row")
    reason = forms.CharField(required=False, max_length=200)

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields[self.amount].unit = part.unit
        items = part.stock_items.select_related("location")
        paths = location_paths([item.location for item in items])
        self.fields["item"].queryset = items
        names = unit_names(items, paths)
        self.fields["item"].label_from_instance = lambda item: (
            # The choices are queried again at render time and may hold a newer row.
            (names.get(item.pk) or unit_names([item], paths)[item.pk])
            + f": {format_quantity(item.quantity, part.unit)}"
        )
        if part.container_size is not None:
            self.fields["item"].label = part.container_word(1).capitalize()
            self.fields["item"].label_from_instance = lambda item: container_text(
                item, part, paths.get(item.location_id, item.location.name)
            )

    def clean_item(self) -> StockItem:
        item = self.cleaned_data["item"]  # declared first, so before the amount
        self.fields[self.amount].current = item.quantity
        return item


class QuickStockForm(CatalogForm):
    """One tap on the part page: a step button, or the typed amount, on one stock row."""

    item = forms.ModelChoiceField(queryset=StockItem.objects.none(), label="Stock row")
    do = forms.ChoiceField(
        choices=[(c, c) for c in ("use", "use-step", "add", "add-step")]
    )
    amount = forms.CharField(required=False)
    amount_unit = forms.CharField(required=False)

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.part = part
        self.fields["item"].queryset = part.stock_items.select_related("location")

    def clean(self) -> dict:
        data = super().clean()
        do = data.get("do", "")
        step = do.endswith("-step")
        text = UNITS[self.part.unit].step if step else data.get("amount", "")
        # The step buttons are labelled in the part's unit, whatever the dropdown says.
        typed = None if step else data.get("amount_unit")
        if do.startswith("use") and self.part.is_tool:
            self.add_error(None, "A tool is not used up.")
        elif do.startswith("add") and self.part.tracked_individually:
            self.add_error(None, "Receive each tracked item on its own.")
        elif not text:
            self.add_error(None, "Enter an amount.")
        else:
            try:
                item = data.get("item")
                taking = data.get("do", "").startswith("use")
                data["quantity"] = parse_quantity(
                    text,
                    self.part.unit,
                    typed_unit=typed,
                    current=item.quantity if item and taking else None,
                )
            except ValueError as exc:
                self.add_error(None, str(exc))
        return data


class AdjustForm(_ItemForm):
    amount = "delta"
    delta = QuantityField(allow_negative=True, label="Change (negative removes)")


class SetQuantityForm(_ItemForm):
    amount = "quantity"
    quantity = QuantityField(label="Counted quantity")
