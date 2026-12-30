from django.urls import path

from . import views

app_name = "shopping"
urlpatterns = [
    path("", views.shopping_list, name="list"),
    path("tick/<int:pk>/", views.tick, name="tick"),
    path("export/", views.export, name="export"),
]
