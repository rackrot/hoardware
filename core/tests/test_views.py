from django.test import Client
from django.urls import reverse


def test_home_renders(client: Client) -> None:
    response = client.get(reverse("core:home"))

    assert response.status_code == 200


def test_example_partial_is_a_fragment_for_htmx_requests(client: Client) -> None:
    response = client.get(reverse("core:example"), headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert b"<html" not in response.content


def test_example_partial_redirects_direct_visits_home(client: Client) -> None:
    response = client.get(reverse("core:example"))

    assert response.status_code == 302
    assert response["Location"] == reverse("core:home")
