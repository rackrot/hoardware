from django.urls import path

from . import views

app_name = "core"

urlpatterns = [
    path("", views.home, name="home"),
    path("partials/example/", views.example_partial, name="example"),
]
