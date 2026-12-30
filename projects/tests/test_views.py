"""Projects UI: behavior through the views, with stock counters checked after each action."""

import pytest
from django.test import Client
from django.urls import reverse

from inventory.models import PartType
from projects.models import Project, ProjectLine
from projects.services import projects as project_service
from projects.services import reservations
from projects.tests.helpers import counters, planned, stocked, verify_clean

HTMX = {"HTTP_HX_REQUEST": "true"}


def url(name, *args):
    return reverse(f"projects:{name}", args=args)


def has_testid(response, value):
    return f'data-testid="{value}"' in response.content.decode()


@pytest.mark.django_db
def test_anonymous_is_redirected_to_login(client):
    project = planned()
    for target in (url("list"), url("detail", project.pk), url("create")):
        response = client.get(target)
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]
    response = client.post(url("status", project.pk, "cancelled"))
    assert response.status_code == 302
    project.refresh_from_db()
    assert project.status == "planned"


@pytest.mark.django_db
def test_create_project_and_build_bom(client_logged_in):
    part = stocked(10)
    response = client_logged_in.post(
        url("create"), {"name": " Robot ", "description": "d", "status": "planned"}
    )
    project = Project.objects.get()
    assert response.status_code == 302
    assert project.name == "Robot"

    client_logged_in.post(
        url("line_set", project.pk), {"part": part.pk, "quantity": "4"}
    )
    assert ProjectLine.objects.get(project=project).quantity == 4
    client_logged_in.post(
        url("line_set", project.pk), {"part": part.pk, "quantity": "6"}
    )
    assert ProjectLine.objects.get(project=project).quantity == 6
    client_logged_in.post(url("line_remove", project.pk, part.pk))
    assert not ProjectLine.objects.filter(project=project).exists()


@pytest.mark.django_db
def test_create_rejects_blank_name_and_bad_status(client_logged_in):
    response = client_logged_in.post(url("create"), {"name": "  ", "status": "planned"})
    assert response.status_code == 200
    response = client_logged_in.post(url("create"), {"name": "x", "status": "done"})
    assert response.status_code == 200
    assert not Project.objects.exists()


@pytest.mark.django_db
def test_edit_updates_name(client_logged_in):
    project = planned()
    response = client_logged_in.post(
        url("edit", project.pk), {"name": "Renamed", "description": ""}
    )
    assert response.status_code == 302
    project.refresh_from_db()
    assert project.name == "Renamed"


@pytest.mark.django_db
def test_invalid_quantity_is_a_message_not_a_500(client_logged_in):
    part = stocked(10)
    project = planned()
    for bad in ("abc", "0", "-3", "1.5", ""):
        response = client_logged_in.post(
            url("line_set", project.pk), {"part": part.pk, "quantity": bad}, **HTMX
        )
        assert response.status_code == 200
        assert 'data-level="error"' in response.content.decode()
    assert not ProjectLine.objects.exists()


@pytest.mark.django_db
def test_list_filters_by_status(client_logged_in):
    planned(name="Alpha")
    done = planned(name="Beta")
    project_service.set_status(done, "cancelled")
    response = client_logged_in.get(url("list"), {"status": "cancelled"})
    assert [p.name for p in response.context["projects"]] == ["Beta"]
    response = client_logged_in.get(url("list"), {"status": "bogus"})
    assert len(response.context["projects"]) == 2


@pytest.mark.django_db
def test_detail_shows_held_consumed_and_shortfall(client_logged_in):
    part = stocked(3)
    project = planned((part, 5))
    response = client_logged_in.get(url("detail", project.pk))
    (row,) = response.context["rows"]
    assert (row.quantity, row.held, row.consumed, row.shortfall) == ("5", "0", "0", "2")
    assert row.state == "short"
    assert response.context["summary"]["short"] == 1
    assert "/shopping/?project=" in response.content.decode()


@pytest.mark.django_db
def test_reserved_elsewhere_state(client_logged_in):
    part = stocked(5)
    other = planned((part, 5), name="Other")
    reservations.reserve(other)
    mine = planned((part, 4))
    response = client_logged_in.get(url("detail", mine.pk))
    assert response.context["rows"][0].state == "elsewhere"


@pytest.mark.django_db
def test_reserve_all_and_release_all_move_available(client_logged_in):
    part = stocked(10)
    project = planned((part, 4))
    response = client_logged_in.post(url("reserve", project.pk), **HTMX)
    assert response.status_code == 200
    assert counters(part) == (10, 4)
    assert ProjectLine.objects.get().reserved == 4

    client_logged_in.post(url("release", project.pk), **HTMX)
    assert counters(part) == (10, 0)
    verify_clean()


@pytest.mark.django_db
def test_per_line_reserve_and_release_with_quantity(client_logged_in):
    part = stocked(10)
    project = planned((part, 6))
    client_logged_in.post(
        url("reserve", project.pk), {"part": part.pk, "quantity": "5"}
    )
    assert counters(part) == (10, 5)
    client_logged_in.post(
        url("release", project.pk), {"part": part.pk, "quantity": "2"}
    )
    assert counters(part) == (10, 3)
    client_logged_in.post(url("release", project.pk), {"part": part.pk})
    assert counters(part) == (10, 0)
    verify_clean()


@pytest.mark.django_db
def test_reserving_more_than_available_is_refused(client_logged_in):
    part = stocked(2)
    project = planned((part, 6))
    response = client_logged_in.post(
        url("reserve", project.pk), {"part": part.pk, "quantity": "5"}, **HTMX
    )
    assert response.status_code == 200
    assert 'data-level="error"' in response.content.decode()
    assert counters(part) == (2, 0)


@pytest.mark.django_db
def test_done_confirm_page_then_done_lowers_on_hand(client_logged_in):
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)
    assert client_logged_in.get(url("status", project.pk, "done")).status_code == 200
    client_logged_in.post(url("status", project.pk, "active"))
    client_logged_in.post(url("status", project.pk, "done"))
    project.refresh_from_db()
    assert project.status == "done"
    assert counters(part) == (6, 0)
    assert ProjectLine.objects.get().consumed == 4
    verify_clean()


@pytest.mark.django_db
def test_cancel_restores_available(client_logged_in):
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)
    assert counters(part) == (10, 4)
    client_logged_in.post(url("status", project.pk, "cancelled"))
    project.refresh_from_db()
    assert project.status == "cancelled"
    assert counters(part) == (10, 0)


@pytest.mark.django_db
def test_short_done_keeps_project_open_and_lists_shortfall(client_logged_in):
    part = stocked(3, name="Resistor")
    project = planned((part, 5))
    response = client_logged_in.post(url("status", project.pk, "done"))
    assert response.status_code == 409
    assert [(p.name, m) for p, m in response.context["shortfalls"]] == [
        ("Resistor", "2")
    ]
    assert has_testid(response, "allow-partial")
    project.refresh_from_db()
    assert project.status == "planned"
    assert counters(part) == (3, 0)


@pytest.mark.django_db
def test_allow_partial_consumes_what_is_available(client_logged_in):
    part = stocked(3)
    project = planned((part, 5))
    client_logged_in.post(url("status", project.pk, "done"), {"allow_partial": "1"})
    project.refresh_from_db()
    assert project.status == "done"
    assert counters(part) == (0, 0)
    verify_clean()


@pytest.mark.django_db
def test_invalid_transition_and_closed_project_edits_are_messages(client_logged_in):
    part = stocked(5)
    project = planned((part, 2))
    project_service.set_status(project, "cancelled")
    response = client_logged_in.post(url("status", project.pk, "active"), follow=True)
    assert response.status_code == 200
    assert [str(m) for m in response.context["messages"]]
    response = client_logged_in.post(
        url("line_set", project.pk), {"part": part.pk, "quantity": "3"}, **HTMX
    )
    assert response.status_code == 200
    assert ProjectLine.objects.get().quantity == 2
    assert client_logged_in.post(url("status", project.pk, "bogus")).status_code == 404


@pytest.mark.django_db
def test_unknown_project_is_404(client_logged_in):
    assert client_logged_in.get(url("detail", 999)).status_code == 404
    assert client_logged_in.post(url("reserve", 999)).status_code == 404


@pytest.mark.django_db
def test_actions_require_post(client_logged_in):
    project = planned()
    assert client_logged_in.get(url("reserve", project.pk)).status_code == 405
    assert client_logged_in.get(url("line_set", project.pk)).status_code == 405


@pytest.mark.django_db
def test_part_search_returns_matching_options(client_logged_in):
    stocked(1, name="Capacitor")
    stocked(1, name="Resistor")
    response = client_logged_in.get(url("part_search"), {"q": "cap"})
    parts = list(response.context["parts"])
    assert [p.name for p in parts] == ["Capacitor"]
    assert PartType.objects.count() == 2


@pytest.mark.django_db
def test_done_submitted_twice_consumes_once(client_logged_in):
    part = stocked(10)
    project = planned((part, 4))
    reservations.reserve(project)
    client_logged_in.post(url("status", project.pk, "done"))
    response = client_logged_in.post(url("status", project.pk, "done"))
    assert response.status_code == 302
    assert counters(part) == (6, 0)
    assert ProjectLine.objects.get().consumed == 4
    verify_clean()


@pytest.mark.django_db
def test_allow_partial_only_honored_from_post_body(client_logged_in):
    part = stocked(3)
    project = planned((part, 5))
    client_logged_in.get(url("status", project.pk, "done"), {"allow_partial": "1"})
    response = client_logged_in.post(
        url("status", project.pk, "done") + "?allow_partial=1"
    )
    assert response.status_code == 409
    project.refresh_from_db()
    assert project.status == "planned"
    assert counters(part) == (3, 0)


@pytest.mark.django_db
def test_confirm_page_for_closed_project_redirects(client_logged_in):
    project = planned()
    project_service.set_status(project, "cancelled")
    for new_status in ("done", "cancelled"):
        response = client_logged_in.get(url("status", project.pk, new_status))
        assert response.status_code == 302
        assert response["Location"] == url("detail", project.pk)


@pytest.mark.django_db
def test_htmx_response_carries_oob_notice_with_role(client_logged_in):
    part = stocked(10)
    project = planned((part, 4))
    ok = client_logged_in.post(url("reserve", project.pk), **HTMX)
    assert ok.context["oob"]
    assert ok.context["level"] == "success"
    assert 'role="status"' in ok.content.decode()
    bad = client_logged_in.post(
        url("line_set", project.pk), {"part": part.pk, "quantity": "x"}, **HTMX
    )
    assert bad.context["level"] == "error"
    assert 'role="alert"' in bad.content.decode()
    plain = client_logged_in.get(url("detail", project.pk))
    assert not plain.context.get("oob")


@pytest.mark.django_db
def test_csrf_is_enforced(user):
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(user)
    part = stocked(10)
    project = planned((part, 4))
    assert strict.post(url("reserve", project.pk)).status_code == 403
    assert counters(part) == (10, 0)


@pytest.mark.django_db
def test_part_without_a_line_is_refused(client_logged_in):
    part, other = stocked(10), stocked(10)
    project = planned((part, 4))
    response = client_logged_in.post(url("line_remove", project.pk, other.pk), **HTMX)
    assert response.status_code == 200
    assert response.context["level"] == "error"
    response = client_logged_in.post(
        url("reserve", project.pk), {"part": other.pk, "quantity": "1"}, **HTMX
    )
    assert response.context["level"] != "success"
    assert counters(other) == (10, 0)
    assert ProjectLine.objects.filter(project=project).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad", ["abc", "-1", "1.5", "0", "NaN", "Infinity", "1e999", "9" * 40, " "]
)
def test_bad_quantities_never_500(client_logged_in, bad):
    part = stocked(10)
    project = planned((part, 4))
    for name in ("line_set", "reserve", "release"):
        response = client_logged_in.post(
            url(name, project.pk), {"part": part.pk, "quantity": bad}, **HTMX
        )
        assert response.status_code == 200
    assert ProjectLine.objects.get().quantity == 4
    assert counters(part) == (10, 0)


@pytest.mark.django_db
def test_unit_scaled_quantity_is_parsed_with_part_unit(client_logged_in):
    part = stocked(5000, unit="g")
    project = planned()
    client_logged_in.post(
        url("line_set", project.pk), {"part": part.pk, "quantity": "1.5"}
    )
    assert ProjectLine.objects.get().quantity == 1500


@pytest.mark.django_db
def test_fully_reserved_line_shows_as_held(client_logged_in):
    part = stocked(5)
    project = planned((part, 4))
    reservations.reserve(project)
    response = client_logged_in.get(url("detail", project.pk))
    assert response.context["rows"][0].state == "held"
    assert response.context["summary"]["held"] == 1
    assert 'data-state="held"' in response.content.decode()


@pytest.mark.django_db
def test_partial_reserve_offers_only_the_free_amount(client_logged_in):
    part = stocked(5)
    project = planned((part, 8))
    (row,) = client_logged_in.get(url("detail", project.pk)).context["rows"]
    assert (row.can_reserve, row.reserve_amount) == (True, "5")
    client_logged_in.post(url("reserve", project.pk), {"part": part.pk})
    (row,) = client_logged_in.get(url("detail", project.pk)).context["rows"]
    assert (row.can_reserve, row.can_release) == (False, True)
    assert counters(part) == (5, 5)


@pytest.mark.django_db
def test_list_reports_readiness_of_open_projects_only(client_logged_in):
    part = stocked(5)
    planned((part, 4), (stocked(1), 3), name="Open")
    done = planned((part, 1), name="Closed")
    project_service.set_status(done, "cancelled")
    response = client_logged_in.get(url("list"))
    cards = {c.project.name: c.summary for c in response.context["cards"]}
    assert (cards["Open"]["covered"], cards["Open"]["short"]) == (1, 1)
    assert cards["Closed"] is None


@pytest.mark.django_db
def test_list_query_count_does_not_grow_with_projects(
    client_logged_in, django_assert_max_num_queries
):
    part = stocked(5)
    for i in range(8):
        planned((part, 2), name=f"P{i}")
    with django_assert_max_num_queries(6):
        response = client_logged_in.get(url("list"))
    assert [c.summary["available"] for c in response.context["cards"]] == [1] * 8


@pytest.mark.django_db
def test_release_of_nothing_without_script_is_a_toast_without_undo(client_logged_in):
    project = planned((stocked(5), 2))
    response = client_logged_in.post(url("release", project.pk), follow=True)
    assert has_testid(response, "toast")
    assert not has_testid(response, "toast-undo")
    assert 'class="hw-notice"' not in response.content.decode()
