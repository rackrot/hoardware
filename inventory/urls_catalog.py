from django.urls import path

from . import views_catalog as views

app_name = "inventory"

urlpatterns = [
    path("", views.part_list, name="catalog_list"),
    path("units/", views.unit_select, name="unit_select"),
    path("parts/new/", views.part_create, name="part_create"),
    path("parts/<int:pk>/", views.part_detail, name="part_detail"),
    path("parts/<int:pk>/edit/", views.part_edit, name="part_edit"),
    path(
        "parts/<int:pk>/stock/receive/",
        views.part_stock_receive,
        name="part_stock_receive",
    ),
    path(
        "parts/<int:pk>/stock/adjust/",
        views.part_stock_adjust,
        name="part_stock_adjust",
    ),
    path("parts/<int:pk>/stock/set/", views.part_stock_set, name="part_stock_set"),
    path(
        "parts/<int:pk>/stock/quick/",
        views.part_stock_quick,
        name="part_stock_quick",
    ),
    path("categories/", views.category_list, name="category_list"),
    path("categories/<int:pk>/", views.category_detail, name="category_detail"),
    path("categories/<int:pk>/delete/", views.category_delete, name="category_delete"),
    path(
        "categories/<int:pk>/attributes/add/",
        views.attribute_add,
        name="attribute_add",
    ),
    path("attributes/<int:pk>/edit/", views.attribute_edit, name="attribute_edit"),
    path(
        "attributes/<int:pk>/delete/", views.attribute_delete, name="attribute_delete"
    ),
]
