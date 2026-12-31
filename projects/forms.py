"""Forms for the projects UI. They validate and parse input; services do the writing."""

from django import forms

from inventory.models import PartType
from inventory.units import parse_quantity
from projects.models import Project, ProjectLine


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
    """`quantity` is a display value ("1.5") in `quantity_unit`, else the chosen part's."""

    part = forms.ModelChoiceField(PartType.objects.all())
    quantity = forms.CharField()
    quantity_unit = forms.CharField(required=False)
    project: Project | None = None  # whose line the quantity may be restating

    def clean(self):
        cleaned = super().clean()
        part, raw = cleaned.get("part"), cleaned.get("quantity")
        if part is not None and raw not in (None, ""):
            line = ProjectLine.objects.filter(project=self.project, part_type=part)
            try:
                cleaned["quantity"] = parse_quantity(
                    raw,
                    part.unit,
                    typed_unit=cleaned.get("quantity_unit"),
                    current=line.values_list("quantity", flat=True).first(),
                )
            except ValueError as exc:
                self.add_error("quantity", str(exc))
        return cleaned


class LineForm(_PartQuantityForm):
    def __init__(self, project: Project, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.project = project


class HoldForm(_PartQuantityForm):
    """Reserve or release. Blank part means every line, blank quantity means as much as
    possible."""

    part = forms.ModelChoiceField(PartType.objects.all(), required=False)
    quantity = forms.CharField(required=False)
