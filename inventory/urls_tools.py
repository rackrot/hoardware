from django.urls import path

from . import views_tools as views

urlpatterns = [
    path("", views.tool_list, name="tool_list"),
    path("<int:pk>/jobs/", views.job_add, name="job_add"),
    path("jobs/<int:pk>/", views.job_edit, name="job_edit"),
    path("jobs/<int:pk>/done/", views.job_done, name="job_done"),
    path("jobs/<int:pk>/delete/", views.job_delete, name="job_delete"),
    path("<int:pk>/take-out/", views.take_out, name="take_out"),
    path("<int:pk>/condition/", views.set_condition, name="set_condition"),
    path("<int:pk>/contents/", views.set_kit, name="set_kit"),
    path("<int:pk>/write-off/", views.write_off, name="write_off"),
    path("take-outs/<int:pk>/return/", views.return_tool, name="return_tool"),
]
