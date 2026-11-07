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
