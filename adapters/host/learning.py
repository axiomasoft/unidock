"""Synthetic Agelto adapter. Domain labels and scaling stay on the host."""

from decimal import Decimal

from adapters.wire import require


def price(spelling, multiplier):
    require(multiplier in (1, 1000), "unverified unit")
    return {
        "amount": str(Decimal(spelling.replace(",", ".")) * multiplier),
        "unit": "synthetic",
        "rule": "scale/2" if multiplier == 1000 else "literal/1",
    }
