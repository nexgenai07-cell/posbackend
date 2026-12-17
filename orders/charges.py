"""
Charges on an order that are not menu items.

Today that is the delivery fee of a mobile-app order. It lives on
`delivery.OrderDelivery` (not as an OrderItem: an item needs a Product, would
print on kitchen tickets and count in product sales — docs/mobile-app-plan.md,
M0 F1) and every place that totals an order adds it through here, so billing,
the ZATCA invoice, the till, the admin screens and the reports cannot disagree.
"""

from decimal import Decimal

ZERO = Decimal("0.00")


def delivery_fee(order):
    """The delivery fee on this order, 0.00 for everything that has none
    (dine-in, POS, QR, web, pickup) and for a cancelled order."""
    if getattr(order, "status", None) == "cancelled":
        return ZERO
    info = getattr(order, "delivery_info", None)  # reverse OneToOne; missing -> None
    fee = getattr(info, "delivery_fee", None)
    return fee if fee else ZERO
