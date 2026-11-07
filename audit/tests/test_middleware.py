import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import path

from audit.context import actor
from audit.middleware import AuditContextMiddleware


def whoami(request):
    ctx = actor()
    return HttpResponse(f"{ctx.user_id}|{ctx.username}|{ctx.source}|{ctx.read_only}")


urlpatterns = [path("whoami/", whoami)]


def run(user) -> list:
    seen = []

    def get_response(request):
        seen.append(actor())
        return HttpResponse()

    request = RequestFactory().get("/")
    request.user = user
    AuditContextMiddleware(get_response)(request)
    return seen


def test_authenticated_user_becomes_the_web_actor(user) -> None:
    (ctx,) = run(user)

    assert (ctx.user_id, ctx.username, ctx.source) == (user.pk, "maker", "web")
    assert (ctx.token_id, ctx.token_name, ctx.read_only) == (None, "", False)


def test_anonymous_request_keeps_the_system_actor() -> None:
    (ctx,) = run(AnonymousUser())

    assert ctx.source == "system"


def test_actor_is_reset_after_the_request(user) -> None:
    run(user)

    assert actor().source == "system"


def test_actor_is_reset_when_the_view_raises(user) -> None:
    def get_response(request):
        raise RuntimeError

    request = RequestFactory().get("/")
    request.user = user

    with pytest.raises(RuntimeError):
        AuditContextMiddleware(get_response)(request)

    assert actor().source == "system"


def test_logged_in_request_through_the_full_stack_sees_the_user(
    settings, client_logged_in, user
) -> None:
    settings.ROOT_URLCONF = __name__

    response = client_logged_in.get("/whoami/")

    assert response.content.decode() == f"{user.pk}|maker|web|False"
