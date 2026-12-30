from datetime import datetime, time

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts import tokens
from accounts.models import ApiToken


class TokenForm(forms.Form):
    name = forms.CharField(max_length=100)
    read_only = forms.BooleanField(required=False)
    expires_on = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )

    def clean_expires_on(self):
        day = self.cleaned_data["expires_on"]
        if day is not None and day <= timezone.localdate():
            raise forms.ValidationError("Expiry must be in the future.")
        return day


def _render_list(request, form, new_secret=None, status=200):
    base = settings.HOARDWARE_BASE_URL or request.build_absolute_uri("/")
    response = render(
        request,
        "accounts/tokens.html",
        {
            "tokens": ApiToken.objects.filter(user=request.user),
            "form": form,
            "new_secret": new_secret,
            # The same public base as the QR labels (inventory.labels.scan_url).
            "mcp_url": f"{base.rstrip('/')}/mcp",
        },
        status=status,
    )
    if new_secret:
        response["Cache-Control"] = "no-store"
    return response


@login_required
def token_list(request):
    if request.method != "POST":
        return _render_list(request, TokenForm())
    form = TokenForm(request.POST)
    if not form.is_valid():
        return _render_list(request, form, status=400)
    day = form.cleaned_data["expires_on"]
    expires_at = timezone.make_aware(datetime.combine(day, time.max)) if day else None
    _, raw = tokens.create_token(
        request.user,
        form.cleaned_data["name"],
        read_only=form.cleaned_data["read_only"],
        expires_at=expires_at,
    )
    return _render_list(request, TokenForm(), new_secret=raw)


@login_required
@require_http_methods(["GET", "POST"])
def token_revoke(request, pk):
    """Revoking cannot be undone, so GET asks for confirmation and POST revokes."""
    token = get_object_or_404(ApiToken, pk=pk, user=request.user)
    if request.method == "GET":
        if token.revoked_at:
            return redirect("accounts:tokens")
        return render(request, "accounts/token_revoke.html", {"token": token})
    tokens.revoke(token)
    return redirect("accounts:tokens")
