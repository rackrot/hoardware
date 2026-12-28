from django.conf import settings
from django.contrib.auth import middleware
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect
from django_htmx.http import HttpResponseClientRedirect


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
