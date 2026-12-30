from django.urls import path

from . import views_tools as views

urlpatterns = [
    path("", views.tool_list, name="tool_list"),
]
