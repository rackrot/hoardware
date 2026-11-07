from django.urls import path

from inventory import views_locations as views

app_name = "inventory"
urlpatterns = [
    path("", views.location_tree, name="location_tree"),
    path("new/", views.location_create, name="location_create"),
    path("<int:pk>/", views.location_detail, name="location_detail"),
    path("<int:pk>/rename/", views.location_rename, name="location_rename"),
    path("<int:pk>/move/", views.location_move, name="location_move"),
    path("<int:pk>/delete/", views.location_delete, name="location_delete"),
    path("<int:pk>/move-stock/", views.location_move_stock, name="location_move_stock"),
]
