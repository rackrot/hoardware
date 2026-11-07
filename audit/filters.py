"""Filters for the audit list (PLAN S14)."""

import django_filters
from django.contrib.auth import get_user_model
from django.db.models import QuerySet

from audit.models import AuditChange, AuditEvent


class AuditEventFilter(django_filters.FilterSet):
    user = django_filters.ModelChoiceFilter(queryset=get_user_model().objects.all())
    source = django_filters.ChoiceFilter(choices=AuditEvent.Source.choices)
    # Prefix match, so `stock.` or `project.` select a whole family of actions.
    action = django_filters.CharFilter(lookup_expr="startswith")
    date = django_filters.DateFromToRangeFilter(field_name="at")
    model = django_filters.ChoiceFilter(method="filter_model", choices=())

    class Meta:
        model = AuditEvent
        fields: list[str] = []

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        labels = (
            AuditChange.objects.order_by().values_list("model", flat=True).distinct()
        )
        self.filters["model"].extra["choices"] = [(m, m) for m in sorted(set(labels))]

    def filter_model(
        self, queryset: QuerySet[AuditEvent], name: str, value: str
    ) -> QuerySet[AuditEvent]:
        if not value:
            return queryset
        return queryset.filter(changes__model=value).distinct()
