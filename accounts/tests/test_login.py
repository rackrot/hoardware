from django.contrib.sessions.models import Session
from django.test import Client


def test_anonymous_home_redirects_to_login(client: Client) -> None:
    response = client.get("/")

    assert response.status_code == 302
    assert response["Location"].startswith("/accounts/login/")


def test_anonymous_can_open_login_page(client: Client) -> None:
    assert client.get("/accounts/login/").status_code == 200


def test_login_with_valid_credentials_starts_a_session(client: Client, user) -> None:
    response = client.post("/accounts/login/", {"username": "maker", "password": "pw"})

    assert response.status_code == 302
    assert client.get("/").status_code == 200


def test_logout_is_post_only_and_ends_session(client_logged_in: Client) -> None:
    assert client_logged_in.get("/accounts/logout/").status_code == 405

    response = client_logged_in.post("/accounts/logout/")

    assert response.status_code == 302
    assert response["Location"] == "/accounts/login/"
    assert client_logged_in.get("/").status_code == 302


def test_expired_htmx_request_sends_the_whole_page_to_login(client: Client, db) -> None:
    response = client.post(
        "/catalog/parts/1/stock/adjust/",
        headers={
            "HX-Request": "true",
            "HX-Current-URL": "http://testserver/catalog/parts/1/?tab=stock",
        },
    )

    assert response.headers["HX-Redirect"] == (
        "/accounts/login/?next=/catalog/parts/1/%3Ftab%3Dstock"
    )


def test_expired_post_does_not_return_to_a_post_only_url(client: Client, db) -> None:
    response = client.post("/accounts/tokens/1/revoke/")

    assert response.status_code == 302
    assert response["Location"] == "/accounts/login/"


def test_logout_runs_for_an_anonymous_session(client: Client, db) -> None:
    session = client.session
    session["leftover"] = "value"
    session.save()

    response = client.post("/accounts/logout/")

    assert response["Location"] == "/accounts/login/"
    assert not Session.objects.filter(session_key=session.session_key).exists()
