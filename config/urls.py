from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from inventory import (
    urls_catalog,
    urls_data,
    urls_labels,
    urls_locations,
    urls_photos,
    urls_tools,
)

# One shared "inventory" namespace: including each urls_* module by name would register
# the same namespace five times and only one would reverse (urls.W005).
inventory_urls = [
    path("catalog/", include(urls_catalog.urlpatterns)),
    path("locations/", include(urls_locations.urlpatterns)),
    path("data/", include(urls_data.urlpatterns)),
    path("tools/", include(urls_tools.urlpatterns)),
    # Declares its own labels/, scan/ and s/ prefixes.
    path("", include(urls_labels.urlpatterns)),
    path("photos/", include(urls_photos.urlpatterns)),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("", include((inventory_urls, "inventory"))),
    path("projects/", include("projects.urls")),
    path("shopping/", include("shopping.urls")),
    path("audit/", include("audit.urls")),
    path("", include("core.urls")),
]

if "debug_toolbar" in settings.INSTALLED_APPS:
    urlpatterns.append(path("__debug__/", include("debug_toolbar.urls")))
