from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render


def home(request: HttpRequest) -> HttpResponse:
    return render(request, "core/home.html")


def example_partial(request: HttpRequest) -> HttpResponse:
    """Fragment swapped into the home page by htmx; direct visits go back to the page."""
    if not request.htmx:
        return redirect("core:home")
    return render(request, "core/partials/example.html")
