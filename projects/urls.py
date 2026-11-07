from django.urls import path

from projects import views

app_name = "projects"
urlpatterns = [
    path("", views.project_list, name="list"),
    path("new/", views.project_create, name="create"),
    path("part-search/", views.part_search, name="part_search"),
    path("<int:pk>/", views.project_detail, name="detail"),
    path("<int:pk>/edit/", views.project_edit, name="edit"),
    path("<int:pk>/lines/", views.line_set, name="line_set"),
    path("<int:pk>/lines/<int:part_id>/remove/", views.line_remove, name="line_remove"),
    path("<int:pk>/reserve/", views.reserve_stock, name="reserve"),
    path("<int:pk>/release/", views.release_stock, name="release"),
    path("<int:pk>/status/<str:new_status>/", views.status_change, name="status"),
]
