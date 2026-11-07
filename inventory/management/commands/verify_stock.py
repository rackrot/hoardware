"""Check the cached stock counters against the rows (PLAN 2.4, invariant 2).

Exits 1 on any drift. There is deliberately no --fix: drift is a bug to investigate.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from inventory.models import PartType
from inventory.services.stock import HOLDING_STATUSES, recompute
from projects.models import ProjectLine


class Command(BaseCommand):
    help = "Verify PartType.on_hand/reserved against stock rows and project lines."

    def handle(self, *args, **options) -> None:
        problems: list[str] = []
        # One transaction so concurrent writers cannot show up as drift.
        with transaction.atomic():
            for part in PartType.objects.order_by("pk"):
                on_hand, reserved = recompute(part)
                if (part.on_hand, part.reserved) != (on_hand, reserved):
                    problems.append(
                        f"part {part.pk} {part.name!r}: on_hand cached {part.on_hand} "
                        f"actual {on_hand}, reserved cached {part.reserved} actual {reserved}"
                    )
            stale = ProjectLine.objects.filter(reserved__gt=0).exclude(
                project__status__in=HOLDING_STATUSES
            )
            problems.extend(
                f"line {line.pk} of {line.project.get_status_display().lower()} project "
                f"{line.project_id} {line.project.name!r} still reserves {line.reserved}"
                for line in stale.select_related("project")
            )
        for problem in problems:
            self.stdout.write(problem)
        if problems:
            raise CommandError(f"stock drift in {len(problems)} place(s)")
        self.stdout.write("stock counters are consistent")
