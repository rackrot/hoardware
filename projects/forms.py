"""Forms for the projects UI. They validate and parse input; services do the writing."""

from django import forms

from inventory.models import PartType
from inventory.units import parse_quantity
from projects.models import Project


class ProjectForm(forms.Form):
    name = forms.CharField(max_length=200)
    description = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3})
    )


class NewProjectForm(ProjectForm):
    status = forms.ChoiceField(
        choices=[
            (Project.Status.PLANNED, "Planned"),
            (Project.Status.ACTIVE, "Active"),
        ],
        initial=Project.Status.PLANNED,
    )


class _PartQuantityForm(forms.Form):
    """`quantity` is a display value ("1.5") parsed with the chosen part's unit."""

    part = forms.ModelChoiceField(PartType.objects.all())
    quantity = forms.CharField()

    def clean(self):
        cleaned = super().clean()
        part, raw = cleaned.get("part"), cleaned.get("quantity")
        if part is not None and raw not in (None, ""):
            try:
                cleaned["quantity"] = parse_quantity(raw, part.unit)
            except ValueError as exc:
                self.add_error("quantity", str(exc))
        return cleaned


class LineForm(_PartQuantityForm):
    pass


class HoldForm(_PartQuantityForm):
    """Reserve or release. Blank part means every line, blank quantity means as much as
    possible."""

    part = forms.ModelChoiceField(PartType.objects.all(), required=False)
    quantity = forms.CharField(required=False)
