from django.urls import path

from . import views_tools as views

urlpatterns = [
    path("", views.tool_list, name="tool_list"),
    path("<int:pk>/jobs/", views.job_add, name="job_add"),
    path("jobs/<int:pk>/", views.job_edit, name="job_edit"),
    path("jobs/<int:pk>/done/", views.job_done, name="job_done"),
    path("jobs/<int:pk>/delete/", views.job_delete, name="job_delete"),
]
