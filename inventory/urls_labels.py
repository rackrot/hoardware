from django.urls import path, re_path

from inventory import views_labels as views
from inventory.labels import CODE_RE

app_name = "inventory"
urlpatterns = [
    path("labels/", views.labels, name="labels"),
    path("scan/", views.scan, name="scan"),
    # Malformed codes never match, so they 404 before reaching the view.
    re_path(rf"^s/(?P<code>{CODE_RE.pattern})/$", views.resolve, name="resolve"),
]
