from django.urls import path

from inventory import views_photos as v

app_name = "inventory"
urlpatterns = [
    path("<int:pk>/", v.serve, name="photo"),
    path("<int:pk>/thumb/", v.serve, {"variant": "thumb"}, name="photo_thumb"),
    path("upload/", v.ticket_upload, name="photo_ticket_upload"),
    path("part/<int:part_id>/thumb/", v.part_thumb, name="part_thumb"),
    path("part/<int:part_id>/gallery/", v.gallery, name="part_gallery"),
    path("part/<int:part_id>/upload/", v.upload, name="photo_upload"),
    path("part/<int:part_id>/reorder/", v.reorder, name="photo_reorder"),
    path("part/<int:part_id>/<int:pk>/remove/", v.remove, name="photo_remove"),
    path("part/<int:part_id>/<int:pk>/primary/", v.primary, name="photo_primary"),
    path("part/<int:part_id>/<int:pk>/caption/", v.caption, name="photo_caption"),
]
