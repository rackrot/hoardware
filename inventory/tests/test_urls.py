from django.urls import clear_url_caches, path, reverse


def test_every_inventory_url_module_reverses_in_one_namespace(settings) -> None:
    from inventory import urls_catalog, urls_photos

    stubs = [
        path("c/", lambda r: None, name="catalog_probe"),
        path("p/", lambda r: None, name="photo_probe"),
    ]
    urls_catalog.urlpatterns.append(stubs[0])
    urls_photos.urlpatterns.append(stubs[1])
    try:
        clear_url_caches()
        assert reverse("inventory:catalog_probe") == "/catalog/c/"
        assert reverse("inventory:photo_probe") == "/photos/p/"
    finally:
        urls_catalog.urlpatterns.remove(stubs[0])
        urls_photos.urlpatterns.remove(stubs[1])
        clear_url_caches()
