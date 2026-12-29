import random
import re

from django.test import Client
from django.urls import reverse

from audit.models import AuditEvent
from core.views import projects_needing_attention
from inventory.models import Category, Location, PartType
from projects.models import Project, ProjectLine
from projects.services import availability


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


def test_empty_workshop_add_location_link_opens_a_page(
    client_logged_in: Client,
) -> None:
    page = get_home(client_logged_in).content.decode()
    href = re.search(r'href="([^"]+)"[^>]*data-testid="empty-add-location"', page)[1]

    assert client_logged_in.get(href).status_code == 200


def test_low_stock_flags_only_parts_with_available_below_minimum(
    client_logged_in: Client,
) -> None:
    make_part("below", on_hand=2, min_stock=5)
    make_part("exactly", on_hand=5, min_stock=5)
    make_part("above", on_hand=9, min_stock=5)
    make_part("no-minimum", on_hand=0)
    make_part("reserved-away", on_hand=10, reserved=8, min_stock=5)  # 2 available

    rows = get_home(client_logged_in).context["low_stock"]

    assert {r["part"].name for r in rows} == {"below", "reserved-away"}


def test_dashboard_figures_count_all_low_parts_and_short_projects(
    client_logged_in: Client,
) -> None:
    for i in range(25):
        make_part(f"low{i:02}", on_hand=0, min_stock=1)
    scarce = make_part("scarce", on_hand=0)
    for status in ("active", "planned", "planned", "done"):
        project = Project.objects.create(name=f"{status}-{scarce.pk}", status=status)
        if status != "planned":
            ProjectLine.objects.create(project=project, part_type=scarce, quantity=1)

    context = get_home(client_logged_in).context

    assert context["low_count"] == 25  # not capped like the table
    assert context["low_stock"][0]["min_stock"] == "1"
    assert (context["attention_total"], context["open_project_count"]) == (1, 3)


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


def test_attention_matches_availability_check(db) -> None:
    statuses = list(Project.Status.values)
    for seed in range(60):
        rng = random.Random(seed)  # noqa: S311 (seeded test data)
        Project.objects.all().delete()
        PartType.objects.all().delete()
        parts = [
            make_part(f"s{seed}p{i}", on_hand=rng.randint(0, 12)) for i in range(4)
        ]
        free_to_hold = {p.pk: p.on_hand for p in parts}
        projects = []
        for i in range(rng.randint(2, 6)):
            project = Project.objects.create(
                name=f"s{seed}j{i}", status=rng.choice(statuses)
            )
            projects.append(project)
            for part in rng.sample(parts, rng.randint(1, len(parts))):
                quantity = rng.randint(1, 8)
                consumed = rng.randint(0, quantity)
                hold = rng.randint(0, min(quantity - consumed, free_to_hold[part.pk]))
                free_to_hold[part.pk] -= hold
                ProjectLine.objects.create(
                    project=project,
                    part_type=part,
                    quantity=quantity,
                    consumed=consumed,
                    reserved=hold,
                )
        for part in parts:  # holds from every project count against availability
            part.reserved = part.on_hand - free_to_hold[part.pk]
            part.save()
        open_statuses = (Project.Status.ACTIVE, Project.Status.PLANNED)
        expected = {
            p.pk: sum(1 for s in availability.check(p) if s.shortfall > 0)
            for p in projects
            if p.status in open_statuses
        }
        expected = {k: v for k, v in expected.items() if v}

        rows = projects_needing_attention()

        assert {r["project"].pk: r["short_lines"] for r in rows} == expected, seed
        order = [(-r["short_lines"], r["project"].name.lower()) for r in rows]
        assert order == sorted(order)


def test_attention_list_is_capped_with_total(client_logged_in: Client) -> None:
    scarce = make_part("scarce", on_hand=0)
    for i in range(13):
        project = Project.objects.create(name=f"P{i:02}", status=Project.Status.PLANNED)
        ProjectLine.objects.create(project=project, part_type=scarce, quantity=1)

    context = get_home(client_logged_in).context

    assert len(context["attention"]) == 10
    assert context["attention_total"] == 13
