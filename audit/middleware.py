from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from audit.context import ActorContext, use_actor


class AuditContextMiddleware:
    """Expose the logged-in user as the audit actor for the duration of the request."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not request.user.is_authenticated:
            return self.get_response(request)
        ctx = ActorContext(
            user_id=request.user.pk,
            username=request.user.get_username(),
            token_id=None,
            token_name="",
            source="web",
            read_only=False,
        )
        with use_actor(ctx):
            return self.get_response(request)
