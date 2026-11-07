import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory

APP_LABELS = ("inventory", "projects")


def models_under_test():
    return [m for label in APP_LABELS for m in apps.get_app_config(label).get_models()]


def request_for(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


@pytest.fixture
def superuser_request(db):
    user = get_user_model().objects.create_superuser("root", password="pw")  # noqa: S106
    return request_for(user)


def test_every_model_is_registered():
    assert all(admin.site.is_registered(m) for m in models_under_test())


@pytest.mark.parametrize("model", models_under_test(), ids=lambda m: m._meta.label)
def test_superuser_cannot_add_change_or_delete(model, superuser_request):
    model_admin = admin.site._registry[model]
    assert not model_admin.has_add_permission(superuser_request)
    assert not model_admin.has_change_permission(superuser_request)
    assert not model_admin.has_delete_permission(superuser_request)
    assert model_admin.has_view_permission(superuser_request)
    assert not model_admin.inlines


def test_non_staff_cannot_view(user):
    request = request_for(user)
    assert not any(
        admin.site._registry[m].has_view_permission(request)
        for m in models_under_test()
    )
