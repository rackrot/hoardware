"""Project-wide form rendering."""

from django import forms
from django.forms.renderers import DjangoTemplates


class BoundField(forms.BoundField):
    def label_tag(self, contents=None, attrs=None, label_suffix=None, tag=None):
        """Labels sit above their fields here, so no form gets Django's trailing colon."""
        return super().label_tag(contents, attrs, "", tag)


class FormRenderer(DjangoTemplates):
    bound_field_class = BoundField
