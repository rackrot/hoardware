from django import template

register = template.Library()

# (url, test id suffix, side menu label, icon). The phone bar holds the first four.
DESTINATIONS = [
    ("/", "home", "Dashboard", "layout-dashboard"),
    ("/catalog/", "catalog", "Parts", "package"),
    ("/scan/", "scan", "Scan", "scan-line"),
    ("/projects/", "projects", "Projects", "folder-kanban"),
    ("/locations/", "locations", "Locations", "map-pin"),
    ("/shopping/", "shopping", "Shopping", "shopping-cart"),
    ("/labels/", "labels", "Labels", "tag"),
    ("/data/", "data", "Data", "database"),
    ("/audit/", "audit", "Audit", "history"),
    ("/accounts/tokens/", "tokens", "Tokens", "key-round"),
]


@register.simple_tag(takes_context=True)
def destinations(context) -> list[dict]:
    path = context["request"].path_info
    return [
        {
            "url": url,
            "key": key,
            "label": label,
            "icon": icon,
            # A section stays current on the pages below it; "/" only on itself.
            "current": path == url if url == "/" else path.startswith(url),
        }
        for url, key, label, icon in DESTINATIONS
    ]
