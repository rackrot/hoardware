"""Units that would read the same are told apart by their stock codes."""

import pytest
from django.urls import reverse
from django.utils import timezone

from inventory.services import stock, tools
from inventory.tests.factories import make_category, make_location, make_part
from projects.tests.helpers import planned, stocked


@pytest.mark.django_db
def test_identical_units_are_named_with_their_stock_codes(client_logged_in):
    part = make_part(
        make_category(), name="Drill", is_tool=True, tracked_individually=True
    )
    shelf = make_location("Shelf")
    first, second = (stock.receive(part, shelf, 1) for _ in range(2))
    project = planned((stocked(1), 1), name="Shed")
    tools.take_out(first, project=project)
    tools.save_job(second, name="Lubricate", due_on=timezone.localdate())

    page = client_logged_in.get(reverse("inventory:part_detail", args=[part.pk])).text
    for item in (first, second):
        # Contents, condition, job picker, stock pickers.
        assert f"<strong>Shelf [{item.code}]</strong>" in page
        assert f">Shelf [{item.code}]</option>" in page

    listed = client_logged_in.get(reverse("inventory:tool_list")).text
    assert (first.code in listed, second.code in listed) == (True, True)
    on_project = client_logged_in.get(
        reverse("projects:detail", args=[project.pk])
    ).text
    assert (first.code in on_project, second.code in on_project) == (True, False)
