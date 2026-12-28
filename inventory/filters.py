"""Flat filters for the parts list (PLAN S8). Attribute filters are not part of v1."""

import django_filters
from django import forms
from django.db.models import F, Q, QuerySet

from inventory.forms_catalog import LocationChoiceField
from inventory.models import Category, Location, PartType, StockItem


class LocationFilter(django_filters.ModelChoiceFilter):
    field_class = LocationChoiceField


class PartTypeFilter(django_filters.FilterSet):
    q = django_filters.CharFilter(method="filter_q", label="Search", max_length=100)
    category = django_filters.ModelChoiceFilter(queryset=Category.objects.all())
    location = LocationFilter(queryset=Location.objects.all(), method="filter_location")
    low_stock = django_filters.BooleanFilter(
        method="filter_low_stock",
        label="Low stock only",
        widget=forms.CheckboxInput,
    )

    class Meta:
        model = PartType
        fields: list[str] = []

    def filter_q(self, queryset: QuerySet, name: str, value: str) -> QuerySet:
        return queryset.filter(
            Q(name__icontains=value) | Q(category__name__icontains=value)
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
        return queryset.filter(min_stock__isnull=False, on_hand__lt=F("min_stock"))
