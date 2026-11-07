from django.test import Client
from django.urls import reverse

from audit.models import AuditEvent
from inventory.models import Category, Location, PartType
from projects.models import Project, ProjectLine


def make_part(name: str, *, on_hand=0, reserved=0, min_stock=None) -> PartType:
    category, _ = Category.objects.get_or_create(name="Misc")
    return PartType.objects.create(
        category=category,
        name=name,
        unit=PartType.Unit.COUNT,
        on_hand=on_hand,
        reserved=reserved,
        min_stock=min_stock,
    )


def get_home(client: Client):
    return client.get(reverse("core:home"))


def test_anonymous_is_redirected_to_login(client: Client, db) -> None:
    response = get_home(client)

    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


def test_empty_workshop_shows_first_action(client_logged_in: Client) -> None:
    response = get_home(client_logged_in)

    assert response.status_code == 200
    assert b'data-testid="empty-state"' in response.content
    assert response.context["low_stock"] == []


def test_low_stock_flags_only_parts_below_minimum_available(
    client_logged_in: Client,
) -> None:
    make_part("below", on_hand=2, min_stock=5)
    make_part("exactly", on_hand=5, min_stock=5)
    make_part("above", on_hand=9, min_stock=5)
    make_part("no-minimum", on_hand=0)
    make_part("reserved-away", on_hand=10, reserved=8, min_stock=5)

    rows = get_home(client_logged_in).context["low_stock"]

    assert {r["part"].name for r in rows} == {"below", "reserved-away"}


def test_low_stock_is_capped_and_worst_first(client_logged_in: Client) -> None:
    for i in range(25):
        make_part(f"p{i:02}", on_hand=i, min_stock=100)

    rows = get_home(client_logged_in).context["low_stock"]

    assert len(rows) == 20
    assert rows[0]["part"].name == "p00"


def test_projects_needing_attention_counts_short_lines(
    client_logged_in: Client,
) -> None:
    scarce = make_part("scarce", on_hand=1)
    plenty = make_part("plenty", on_hand=50)
    short = Project.objects.create(name="Short", status=Project.Status.ACTIVE)
    fine = Project.objects.create(name="Fine", status=Project.Status.PLANNED)
    done = Project.objects.create(name="Done", status=Project.Status.DONE)
    ProjectLine.objects.create(project=short, part_type=scarce, quantity=5)
    ProjectLine.objects.create(project=short, part_type=plenty, quantity=5)
    ProjectLine.objects.create(project=fine, part_type=plenty, quantity=5)
    ProjectLine.objects.create(project=done, part_type=scarce, quantity=5)
    # held stock counts toward the line's own need
    held = make_part("held", on_hand=5, reserved=5)
    ProjectLine.objects.create(project=fine, part_type=held, quantity=5, reserved=5)

    rows = get_home(client_logged_in).context["attention"]

    assert [(r["project"].name, r["short_lines"]) for r in rows] == [("Short", 1)]


def test_recent_events_are_latest_ten(client_logged_in: Client) -> None:
    for i in range(12):
        AuditEvent.objects.create(source="web", action="x.y", summary=f"e{i}")

    events = get_home(client_logged_in).context["events"]

    assert len(events) == 10
    assert events[0].summary == "e11"


def test_dashboard_is_read_only(client_logged_in: Client) -> None:
    make_part("a", on_hand=1, min_stock=5)
    before = AuditEvent.objects.count()

    get_home(client_logged_in)

    assert AuditEvent.objects.count() == before


def test_dashboard_query_count_is_bounded(
    client_logged_in: Client, django_assert_max_num_queries
) -> None:
    Location.objects.create(name="Shelf")
    parts = [make_part(f"p{i}", on_hand=1, min_stock=10) for i in range(15)]
    for i in range(8):
        project = Project.objects.create(name=f"P{i}", status=Project.Status.ACTIVE)
        for part in parts[:5]:
            ProjectLine.objects.create(project=project, part_type=part, quantity=3)
    for i in range(12):
        AuditEvent.objects.create(source="web", action="x.y", summary=f"e{i}")

    with django_assert_max_num_queries(12):
        response = get_home(client_logged_in)

    assert response.status_code == 200
    assert len(response.context["attention"]) == 8
