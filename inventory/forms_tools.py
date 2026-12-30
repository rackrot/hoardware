"""Forms for maintenance jobs. Writes happen in `inventory.services.tools`."""

from django import forms
from django.utils import timezone

from inventory.forms_catalog import CatalogForm, QuantityField
from inventory.models import MaintenanceTask, PartType, StockItem, TaskSupply
from inventory.services import stock
from inventory.units import format_amount, format_quantity, parse_quantity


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
    quantity = forms.CharField(required=False, label="Amount each time")

    def clean(self) -> dict:
        data = super().clean()
        part, text = data.get("part"), data.get("quantity")
        if part and not text:
            self.add_error("quantity", "Enter an amount.")
        elif text and not part and "part" not in self.errors:
            self.add_error("part", "Choose the supply.")
        elif part:
            try:
                data["quantity"] = parse_quantity(text, part.unit)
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
            field.label += f" ({part.unit_label})"
            field.initial = format_quantity(min(supply.quantity, free), part.unit)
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
