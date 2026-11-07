"""Filters for the audit list (PLAN S14)."""

import django_filters
from django import forms
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models import QuerySet
from django_filters.widgets import DateRangeWidget, RangeWidget

from audit.models import AuditEvent

# Apps whose models the services record. Listing them avoids a SELECT DISTINCT over the
# ever-growing change table on every request.
AUDITED_APPS = ("inventory", "projects")


def audited_models() -> list[tuple[str, str]]:
    labels = sorted(
        m._meta.label
        for app in AUDITED_APPS
        for m in apps.get_app_config(app).get_models()
    )
    return [(label, label) for label in labels]


class _DateInput(forms.DateInput):
    input_type = "date"


class DateInputRange(DateRangeWidget):
    """Two native date inputs, each with its own accessible name."""

    def __init__(self, attrs=None) -> None:
        widgets = [
            _DateInput(attrs={"aria-label": name}, format="%Y-%m-%d")
            for name in ("From", "To")
        ]
        super(RangeWidget, self).__init__(
            widgets, attrs
        )  # skip RangeWidget's TextInputs


class AuditEventFilter(django_filters.FilterSet):
    user = django_filters.ModelChoiceFilter(queryset=get_user_model().objects.all())
    source = django_filters.ChoiceFilter(choices=AuditEvent.Source.choices)
    # Prefix match, so `stock.` or `project.` select a whole family of actions.
    action = django_filters.CharFilter(lookup_expr="startswith")
    date = django_filters.DateFromToRangeFilter(
        field_name="at", label="Date", widget=DateInputRange
    )
    model = django_filters.ChoiceFilter(
        label="Model", method="filter_model", choices=audited_models
    )

    class Meta:
        model = AuditEvent
        fields: list[str] = []

    def filter_model(
        self, queryset: QuerySet[AuditEvent], name: str, value: str
    ) -> QuerySet[AuditEvent]:
        if not value:
            return queryset
        return queryset.filter(changes__model=value).distinct()
