"""
Delivery reports and the dashboard's delivery figures (docs/mobile-app-plan.md §7).

"On time" uses each order's OWN promised time (`eta_minutes`, worked out from
the owner's settings when the order was placed): an order is on time if it was
delivered within that many minutes of being placed. Orders that were never
given an ETA are left out of the percentage rather than guessed at.
"""

from collections import Counter, defaultdict
from decimal import Decimal

from orders.models import Order, OrderItemStatus, OrderSource

from .models import DeliveryStatus, OrderDelivery
from .orders import overdue_count

ZERO = Decimal("0.00")
_COMPLETED = (DeliveryStatus.DELIVERED, DeliveryStatus.COLLECTED)


def _minutes(info):
    if info.delivered_at and info.placed_at:
        return (info.delivered_at - info.placed_at).total_seconds() / 60
    return None


def _average(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def delivery_report(branch, start, end):
    infos = list(
        OrderDelivery.objects.filter(order__branch=branch, order__source=OrderSource.APP,
                                     order__opened_at__gte=start, order__opened_at__lt=end)
        .select_related("order", "rider", "area").prefetch_related("order__items")
    )
    statuses = Counter(info.delivery_status for info in infos)
    completed = [info for info in infos if info.delivery_status in _COMPLETED]

    def items_total(info):
        return sum((i.price_snapshot * i.quantity for i in info.order.items.all()
                    if i.status != OrderItemStatus.VOIDED), ZERO)

    sales = sum((items_total(i) for i in completed), ZERO)
    fees = sum((i.delivery_fee for i in completed), ZERO)

    timed = [i for i in completed if i.fulfillment == "delivery" and i.eta_minutes and _minutes(i) is not None]
    on_time = sum(1 for i in timed if _minutes(i) <= i.eta_minutes)

    by_area = defaultdict(lambda: {"orders": 0, "fees": ZERO})
    for info in infos:
        if info.fulfillment == "delivery" and info.delivery_status in _COMPLETED:
            label = (info.area.name_en or info.area.name_ar) if info.area_id else ""
            by_area[label]["orders"] += 1
            by_area[label]["fees"] += info.delivery_fee

    riders = defaultdict(list)
    for info in completed:
        if info.rider_id:
            riders[(info.rider_id, info.rider.name)].append(_minutes(info))

    cancelled = [i for i in infos if i.delivery_status == DeliveryStatus.CANCELLED]
    failed = [i for i in infos if i.delivery_status == DeliveryStatus.FAILED]

    return {
        "orders": {
            "total": len(infos),
            "completed": len(completed),
            "cancelled": statuses.get(DeliveryStatus.CANCELLED, 0),
            "failed": statuses.get(DeliveryStatus.FAILED, 0),
            "open": len(infos) - len(completed) - len(cancelled) - len(failed),
        },
        "by_fulfillment": dict(Counter(i.fulfillment for i in infos)),
        "by_payment": dict(Counter(i.payment_choice for i in infos)),
        "sales": sales,
        "delivery_fees": fees,
        "average_minutes": _average([_minutes(i) for i in completed]),
        "on_time": {
            "count": on_time, "of": len(timed),
            "percent": round(100 * on_time / len(timed), 1) if timed else None,
        },
        "cancel_reasons": dict(Counter(i.order.cancel_reason or "—" for i in cancelled)),
        "failure_reasons": dict(Counter(i.failure_reason or "—" for i in failed)),
        "by_area": [{"area": name, **row} for name, row in sorted(by_area.items())],
        "riders": [
            {"id": rider_id, "name": name, "delivered": len(times), "average_minutes": _average(times)}
            for (rider_id, name), times in sorted(riders.items(), key=lambda kv: kv[0][1])
        ],
        "overdue_now": overdue_count(),
    }
