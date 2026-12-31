from django.conf import settings
from django.contrib.auth import middleware
from django.contrib.auth.views import redirect_to_login
from django.db import DEFAULT_DB_ALIAS, OperationalError, transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.utils.deprecation import MiddlewareMixin
from django_htmx.http import HttpResponseClientRedirect, reselect, reswap, retarget


class WriteLockMiddleware(MiddlewareMixin):
    """Run a view that may write in one transaction, so it holds the write lock from
    before it reads: a typed amount is parsed in the unit it is then stored in."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method in ("GET", "HEAD", "OPTIONS", "TRACE") or (
            DEFAULT_DB_ALIAS in getattr(view_func, "_non_atomic_requests", ())
        ):
            return None
        try:
            with transaction.atomic():
                return view_func(request, *view_args, **view_kwargs)
        except OperationalError as exc:
            if not any(words in str(exc) for words in ("locked", "lock timeout")):
                raise
            if not request.htmx:
                return HttpResponse(
                    "The database is busy. Try again in a moment.",
                    status=503,
                    content_type="text/plain",
                )
            # htmx swaps a 503 body, so send it to the toast, whatever the form says.
            response = HttpResponse(render_to_string("core/_busy.html"), status=503)
            return reselect(
                reswap(retarget(response, "#toast"), "innerHTML"), "#busy-toast"
            )


class LoginRequiredMiddleware(middleware.LoginRequiredMiddleware):
    """Django's login wall, for an expired session too.

    htmx requests send the whole page to the login form instead of swapping it into a
    fragment, and `next` never points at a URL that only accepts POST.
    """

    def handle_no_permission(self, request, view_func):
        htmx = request.htmx and not request.htmx.history_restore_request
        if not htmx and request.method in ("GET", "HEAD"):
            return super().handle_no_permission(request, view_func)
        # For htmx, return to the page the user was on, not to the fragment's URL.
        back = request.htmx.current_url_abs_path if htmx else None
        response = (
            redirect_to_login(back, self.get_login_url(view_func))
            if back
            else redirect(settings.LOGIN_URL)
        )
        return HttpResponseClientRedirect(response.url) if htmx else response
