"""Forms for maintenance jobs, take-outs and kit contents. Writes happen in `inventory.services.tools`."""

from django import forms
from django.utils import timezone

from inventory.forms_catalog import (
    AmountField,
    CatalogForm,
    QuantityField,
    chosen_row,
    unit_swap,
)
from inventory.models import (
    MAX_QUANTITY,
    MaintenanceTask,
    PartType,
    StockItem,
    TaskSupply,
)
from inventory.services import stock
from inventory.units import (
    format_amount,
    format_quantity,
    parse_quantity,
    unit_options,
)
from projects.models import Project


def _date_field(**kwargs) -> forms.DateField:
    return forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), **kwargs)


class JobForm(CatalogForm):
    """A job's own fields. `units` are the tool rows to choose from when adding; `job`
    is the one being edited."""

    item = forms.ModelChoiceField(
        queryset=StockItem.objects.none(), label="Which one", empty_label=None
    )
    name = forms.CharField(max_length=200)
    every_days = forms.IntegerField(
        required=False, min_value=1, max_value=36500, label="Every (days)"
    )
    due_on = _date_field(
        required=False,
        label="Due on",
        help_text="The one date, or the next one for a repeating job.",
    )
    notes = forms.CharField(
        required=False, max_length=2000, widget=forms.Textarea(attrs={"rows": 2})
    )

    def __init__(
        self,
        *args,
        units=None,
        labels: dict[int, str] | None = None,
        job: MaintenanceTask | None = None,
        **kwargs,
    ) -> None:
        if job is not None:
            kwargs["initial"] = {
                "name": job.name,
                "every_days": job.every_days,
                "due_on": job.due_on,
                "notes": job.notes,
            }
        super().__init__(*args, **kwargs)
        if units is None or len(units) < 2:
            del self.fields["item"]
            self.only = units[0] if units else None
        else:
            self.fields["item"].queryset = units
            self.fields["item"].label_from_instance = lambda item: labels[item.pk]

    def service_fields(self) -> dict:
        return {
            name: self.cleaned_data[name]
            for name in ("name", "every_days", "due_on", "notes")
        }


class _SupplyChoice(forms.ModelChoiceField):
    def label_from_instance(self, part: PartType) -> str:
        return f"{part.name} ({part.unit_label})"


class SupplyForm(CatalogForm):
    part = _SupplyChoice(
        queryset=PartType.objects.filter(is_tool=False),
        required=False,
        label="Supply",
        empty_label="None",
    )
    quantity = AmountField(required=False, label="Amount each time")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        part = chosen_row(PartType.objects, self["part"].value())
        amount = self.fields["quantity"]
        amount.unit = part.unit if part else None
        amount.widget.swappable = True
        self.fields["part"].widget.attrs |= unit_swap(
            self.add_prefix("quantity"), f"{self['quantity'].auto_id}_unit_slot"
        )

    def clean(self) -> dict:
        data = super().clean()
        part, text = data.get("part"), data.get("quantity")
        if part and not text:
            self.add_error("quantity", "Enter an amount.")
        elif text and not part and "part" not in self.errors:
            self.add_error("part", "Choose the supply.")
        elif part:
            try:
                data["quantity"] = parse_quantity(
                    text, part.unit, typed_unit=self.fields["quantity"].typed_unit
                )
            except ValueError as exc:
                self.add_error("quantity", str(exc))
        return data


SupplyFormSet = forms.formset_factory(SupplyForm, extra=3)


def supply_initial(supplies: list[TaskSupply]) -> list[dict]:
    return [
        {"part": s.part_id, "quantity": format_quantity(s.quantity, s.part.unit)}
        for s in supplies
    ]


def chosen_supplies(formset) -> list[tuple[PartType, int]]:
    """The filled lines of a valid formset."""
    return [
        (data["part"], data["quantity"])
        for data in formset.cleaned_data
        if data.get("part")
    ]


class DoneForm(CatalogForm):
    """One run of a job: what was used, when, and a note."""

    # The job's last log when the form was shown, so a second submit takes nothing.
    seen = forms.IntegerField(widget=forms.HiddenInput)
    done_on = _date_field(label="Date done")
    note = forms.CharField(required=False, max_length=200)

    def __init__(self, job: MaintenanceTask, *args, **kwargs) -> None:
        super().__init__(*args, prefix=f"done-{job.pk}", **kwargs)
        self.fields["done_on"].initial = timezone.localdate()
        self.fields["seen"].initial = max((log.pk for log in job.logs.all()), default=0)
        amounts = {}
        for supply in job.supplies.all():
            part = supply.part
            free = part.on_hand - part.reserved
            field = QuantityField(unit=part.unit, label=f"{part.name} used")
            if not unit_options(part.unit):  # else the dropdown says it
                field.label += f" ({part.unit_label})"
            field.initial = format_quantity(min(supply.quantity, free), part.unit)
            field.current = free  # typing all of it in another unit takes all of it
            if free < supply.quantity:
                held = stock.holders(part)
                field.help_text = f"Only {format_amount(free, part.unit)} " + (
                    f"free; the rest is reserved by {held}." if held else "in stock."
                )
            amounts[f"amount_{part.pk}"] = field
        self.fields = amounts | self.fields

    def amounts(self) -> dict[int, int]:
        return {
            int(name.removeprefix("amount_")): value
            for name, value in self.cleaned_data.items()
            if name.startswith("amount_")
        }


# --- kit contents ----------------------------------------------------------------


def _count_field(minimum: int, label: str) -> forms.IntegerField:
    return forms.IntegerField(
        required=False, min_value=minimum, max_value=MAX_QUANTITY, label=label
    )


class KitLineForm(CatalogForm):
    """One item of a kit. An existing line whose name is cleared is removed."""

    name = forms.CharField(required=False, max_length=200, label="Item")
    quantity = _count_field(1, "Quantity")
    missing = _count_field(0, "Missing")

    def clean(self) -> dict:
        data = super().clean()
        if self.errors:
            return data
        if not data["name"]:
            # Only a new line may be left empty (Django's `empty_permitted`).
            if self.empty_permitted and (data["quantity"] or data["missing"]):
                self.add_error("name", "Enter a name.")
            return data
        data["quantity"] = data["quantity"] or 1
        data["missing"] = data["missing"] or 0
        if data["missing"] > data["quantity"]:
            self.add_error("missing", "More than the quantity.")
        return data


KitFormSet = forms.formset_factory(KitLineForm, extra=5)


class KitForm(CatalogForm):
    """A kit's whole list: `lines` is its formset."""

    item = forms.IntegerField(widget=forms.HiddenInput)
    seen = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, data=None, *, lines: list[dict], **kwargs) -> None:
        key = kwargs["initial"]["item"]
        super().__init__(data, auto_id=f"id_%s_kit{key}", **kwargs)
        self.lines = KitFormSet(data, initial=lines, prefix=f"kit-{key}")

    def is_valid(self) -> bool:
        return all([super().is_valid(), self.lines.is_valid()])

    def chosen(self) -> list[tuple[str, int, int]]:
        """The named lines of a valid form."""
        return [
            (data["name"], data["quantity"], data["missing"])
            for data in self.lines.cleaned_data
            if data.get("name")
        ]


# --- take-outs -----------------------------------------------------------------
#
# Choices are only what the page offers: the views take whatever id was posted and leave
# refusing it to the service, so a second submit says what happened.


def _pick(choices: list[tuple], label: str) -> forms.Widget:
    """A select, or a hidden value when there is nothing to choose."""
    if len(choices) == 1:
        return forms.HiddenInput()
    return forms.Select(choices=choices, attrs={"aria-label": label})


class _ToolForm(CatalogForm):
    def __init__(self, *args, counted: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if not counted:
            del self.fields["quantity"]


class TakeOutForm(_ToolForm):
    """`rows` are `(stock item id, label)` to take from."""

    item = forms.IntegerField(label="From")
    quantity = QuantityField(unit="count", label="How many", initial="1")
    project = forms.ModelChoiceField(
        queryset=Project.objects.filter(status__in=stock.HOLDING_STATUSES),
        required=False,
        empty_label="No project",
    )
    holder = forms.CharField(
        required=False,
        max_length=200,
        label="Or a name",
        help_text="Fill in a project or a name, not both.",
    )
    seen = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, rows: list[tuple] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if rows:
            self.fields["item"].widget = _pick(rows, "From")
            self.fields["item"].initial = rows[0][0]

    def clean(self) -> dict:
        data = super().clean()
        if "project" in data and bool(data["project"]) == bool(data.get("holder")):
            self.add_error(None, "Give a project or a name, not both.")
        return data


class ReturnForm(_ToolForm):
    quantity = QuantityField(unit="count", label="Returning")
    seen = forms.IntegerField(widget=forms.HiddenInput)


class ConditionForm(CatalogForm):
    item = forms.IntegerField(widget=forms.HiddenInput)
    condition = forms.ChoiceField(choices=StockItem.Condition.choices)


class WriteOffForm(_ToolForm):
    """`sources` are `("item:<id>", label)` for units in place and `("out:<id>", label)`
    for those of an open take-out."""

    source = forms.CharField(label="From")
    quantity = QuantityField(unit="count", label="How many", initial="1")
    reason = forms.CharField(
        max_length=200, help_text="Lost or discarded. This closes any take-out."
    )
    seen = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, sources: list[tuple] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if sources:
            self.fields["source"].widget = _pick(sources, "From")
            self.fields["source"].initial = sources[0][0]

    def clean_source(self) -> tuple[str, int]:
        kind, _, pk = self.cleaned_data["source"].partition(":")
        if kind not in ("item", "out") or not pk.isdecimal():
            raise forms.ValidationError("Choose where from.")
        return kind, int(pk)
