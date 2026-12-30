"""Forms for the catalog UI (PLAN S8). Writes happen in the services, not here."""

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.forms.models import ModelChoiceIterator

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
from inventory.services.catalog import CatalogError
from inventory.services.stock import StockError
from inventory.units import format_quantity, parse_quantity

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


class QuantityField(forms.CharField):
    """Display-unit text ("1.5") cleaned to integer base units with the part's unit."""

    def __init__(
        self, *, unit: str | None = None, allow_negative: bool = False, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.unit = unit
        self.allow_negative = allow_negative

    def clean(self, value: str) -> int | None:
        text = super().clean(value)
        if text in self.empty_values:
            return None
        if self.unit is None:
            raise ValidationError("Choose a valid unit first.")
        try:
            return parse_quantity(text, self.unit, allow_negative=self.allow_negative)
        except ValueError as exc:
            raise ValidationError(str(exc)) from None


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
    unit = forms.ChoiceField(choices=PartType.Unit.choices)
    mark = forms.ChoiceField(
        required=False,
        choices=[("", "Package (no mark)"), *PartType.Mark.choices],
        label="Part mark",
        help_text="Shown where the part has no photo.",
    )
    tracked_individually = forms.BooleanField(
        required=False, label="Track each item individually"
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
        lock_unit: bool = False,
        **kwargs,
    ) -> None:
        if part is not None:
            kwargs.setdefault("initial", self._initial(part))
        super().__init__(*args, **kwargs)
        self.category = category
        self.attribute_names: list[str] = []
        for defn in category.attribute_definitions.all():
            name = ATTR_PREFIX + defn.key
            self.fields[name] = self._attribute_field(defn)
            self.attribute_names.append(name)
            if part is not None and defn.key in part.attributes:
                self.initial.setdefault(name, part.attributes[defn.key])
        if lock_unit:  # the service refuses a change once stock exists
            self.fields["unit"].disabled = True
            self.fields["tracked_individually"].disabled = True

    @staticmethod
    def _initial(part: PartType) -> dict:
        min_stock = part.min_stock
        price = part.price_micros
        return {
            "name": part.name,
            "unit": part.unit,
            "mark": part.mark,
            "tracked_individually": part.tracked_individually,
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
        self.fields["min_stock"].unit = unit  # min_stock is declared after unit
        return unit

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
        return cleaned

    def attribute_fields(self) -> list[forms.BoundField]:
        return [self[name] for name in self.attribute_names]

    def main_fields(self) -> list[forms.BoundField]:
        return [f for f in self if f.name not in self.attribute_names]

    def service_fields(self) -> dict:
        """The cleaned values the part services take (call after `is_valid()`)."""
        data = self.cleaned_data
        return {
            "name": data["name"],
            "unit": data["unit"],
            "mark": data["mark"],
            "tracked_individually": data["tracked_individually"],
            "is_tool": data["is_tool"],
            "attributes": data["attributes"],
            "min_stock": data["min_stock"],
            "supplier_url": data["supplier_url"] or None,
            "price_micros": data["price_micros"],
            "notes": data["notes"],
        }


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
    quantity = QuantityField()
    label = forms.CharField(required=False, max_length=200, help_text="Serial or note")
    initial_quantity = QuantityField(required=False, label="Full amount (new spool)")

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["quantity"].unit = part.unit
        if part.tracked_individually and not part.is_tool:
            self.fields["initial_quantity"].unit = part.unit
        else:
            del self.fields["initial_quantity"]


class _ItemForm(CatalogForm):
    item = forms.ModelChoiceField(queryset=Location.objects.none(), label="Stock row")
    reason = forms.CharField(required=False, max_length=200)

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        items = part.stock_items.select_related("location")
        paths = location_paths([item.location for item in items])
        self.fields["item"].queryset = items
        names = unit_names(items, paths)
        self.fields["item"].label_from_instance = lambda item: (
            # The choices are queried again at render time and may hold a newer row.
            (names.get(item.pk) or unit_names([item], paths)[item.pk])
            + f": {format_quantity(item.quantity, part.unit)}"
        )


class QuickStockForm(CatalogForm):
    """One tap on the part page: a step button, or the typed amount, on one stock row."""

    # One tap, in display units.
    STEPS = {"count": "1", "g": "10", "m": "1"}

    item = forms.ModelChoiceField(queryset=StockItem.objects.none(), label="Stock row")
    do = forms.ChoiceField(
        choices=[(c, c) for c in ("use", "use-step", "add", "add-step")]
    )
    amount = forms.CharField(required=False)

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.part = part
        self.fields["item"].queryset = part.stock_items.select_related("location")

    def clean(self) -> dict:
        data = super().clean()
        do = data.get("do", "")
        step = do.endswith("-step")
        text = self.STEPS[self.part.unit] if step else data.get("amount", "")
        if do.startswith("use") and self.part.is_tool:
            self.add_error(None, "A tool is not used up.")
        elif do.startswith("add") and self.part.tracked_individually:
            self.add_error(None, "Receive each tracked item on its own.")
        elif not text:
            self.add_error(None, "Enter an amount.")
        else:
            try:
                data["quantity"] = parse_quantity(text, self.part.unit)
            except ValueError as exc:
                self.add_error(None, str(exc))
        return data


class AdjustForm(_ItemForm):
    delta = QuantityField(allow_negative=True, label="Change (negative removes)")

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(part, *args, **kwargs)
        self.fields["delta"].unit = part.unit


class SetQuantityForm(_ItemForm):
    quantity = QuantityField(label="Counted quantity")

    def __init__(self, part: PartType, *args, **kwargs) -> None:
        super().__init__(part, *args, **kwargs)
        self.fields["quantity"].unit = part.unit
