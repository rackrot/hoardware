from django.db import models


class ShoppingTick(models.Model):
    """One shared "got it" tick per part; unaudited. It counts only while `to_buy <= amount`,
    and the stock service deletes it when stock arrives."""

    part = models.OneToOneField(
        "inventory.PartType", on_delete=models.CASCADE, related_name="shopping_tick"
    )
    amount = models.BigIntegerField()  # base units

    def __str__(self) -> str:
        return f"tick for part {self.part_id}"
