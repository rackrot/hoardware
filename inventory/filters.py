"""Flat filters for the parts list (PLAN S8). Attribute filters are not part of v1."""

import django_filters
from django import forms
from django.db.models import F, Q, QuerySet

from inventory.forms_catalog import LocationChoiceField
from inventory.models import Category, Location, PartType, StockItem


class LocationFilter(django_filters.ModelChoiceFilter):
    field_class = LocationChoiceField


class PartTypeFilter(django_filters.FilterSet):
    q = django_filters.CharFilter(
        method="filter_q",
        label="Search",
        max_length=100,
        widget=forms.TextInput(attrs={"class": "hw-input", "type": "search"}),
    )
    category = django_filters.ModelChoiceFilter(
        queryset=Category.objects.all(),
        widget=forms.Select(attrs={"class": "hw-input"}),
    )
    location = LocationFilter(
        queryset=Location.objects.all(),
        method="filter_location",
        label="Location",
        widget=forms.Select(attrs={"class": "hw-input"}),
    )
    low_stock = django_filters.BooleanFilter(
        method="filter_low_stock",
        label="Low stock only",
        widget=forms.CheckboxInput,
    )

    class Meta:
        model = PartType
        fields: list[str] = []

    def filter_q(self, queryset: QuerySet, name: str, value: str) -> QuerySet:
        """Name, category, code, or the name of a place that holds the part."""
        named = {
            str(pk)
            for pk in Location.objects.filter(name__icontains=value).values_list(
                "pk", flat=True
            )
        }
        # Ids, not path prefixes: many OR-ed prefixes overflow SQLite's expression depth.
        inside = [
            pk
            for pk, path in Location.objects.values_list("pk", "path")
            if named.intersection(path.strip("/").split("/"))
        ]
        held = StockItem.objects.filter(location_id__in=inside, quantity__gt=0)
        return queryset.filter(
            Q(name__icontains=value)
            | Q(category__name__icontains=value)
            | Q(code__icontains=value)
            | Q(pk__in=held.values("part_type"))
        )

    def filter_location(
        self, queryset: QuerySet, name: str, value: Location
    ) -> QuerySet:
        """Parts with stock in the location or anywhere beneath it."""
        held = StockItem.objects.filter(
            location__path__startswith=value.path, quantity__gt=0
        )
        return queryset.filter(pk__in=held.values("part_type"))

    def filter_low_stock(self, queryset: QuerySet, name: str, value: bool) -> QuerySet:
        if not value:
            return queryset
        return queryset.filter(min_stock__gt=F("on_hand") - F("reserved"))
