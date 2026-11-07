"""Read-only admin, see inventory.admin."""

from django.contrib import admin

from inventory.admin import ReadOnlyAdmin

from .models import Consumption, Project, ProjectLine

for model in (Project, ProjectLine, Consumption):
    admin.site.register(model, ReadOnlyAdmin)
