from django.urls import path

from inventory import views_data

app_name = "inventory"
urlpatterns = [
    path("", views_data.index, name="data_index"),
    path("import/", views_data.import_preview, name="data_import"),
    path("import/confirm/", views_data.import_confirm, name="data_import_confirm"),
    *(
        path(
            f"export/{name}.csv",
            views_data.export,
            {"name": name},
            name=f"data_export_{name}",
        )
        for name in views_data.EXPORTS
    ),
]
