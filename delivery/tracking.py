"""
What the app and the admin board are told about one order.

The step list, "can cancel" and "can pay" are decided here, once, on the
server and returned as data — the apps do not work them out themselves
(docs/mobile-app-plan.md §6.3, "no hidden UI logic").
"""

from orders.models import MoyasarRefund, MoyasarPayment, OrderHistory, OrderItemStatus, OrderStatus

from .models import DeliveryStatus, Fulfillment, PaymentChoice
from .services import ZERO

_DELIVERY_STEPS = [
    DeliveryStatus.PLACED, DeliveryStatus.ACCEPTED, DeliveryStatus.PREPARING, DeliveryStatus.READY,
    DeliveryStatus.OUT_FOR_DELIVERY, DeliveryStatus.DELIVERED,
]
_PICKUP_STEPS = [
    DeliveryStatus.PLACED, DeliveryStatus.ACCEPTED, DeliveryStatus.PREPARING, DeliveryStatus.READY_FOR_PICKUP,
    DeliveryStatus.COLLECTED,
]
_END_OF_JOURNEY = (DeliveryStatus.CANCELLED, DeliveryStatus.FAILED)


def _steps(info):
    steps = list(_PICKUP_STEPS if info.fulfillment == Fulfillment.PICKUP else _DELIVERY_STEPS)
    if info.payment_choice == PaymentChoice.ONLINE:
        steps.insert(0, DeliveryStatus.AWAITING_PAYMENT)
    return steps


def _preparing_at(order):
    event = (OrderHistory.objects.filter(order=order, to_status=OrderStatus.PREPARING).order_by("id").first())
    return event.created_at if event else None


def timeline(order):
    """[{key, state: done|current|pending, at}] plus a final cancelled/failed step when it ended that way."""
    info = order.delivery_info
    steps = _steps(info)
    reached_at = {
        DeliveryStatus.AWAITING_PAYMENT: info.created_at,
        DeliveryStatus.PLACED: info.placed_at,
        DeliveryStatus.ACCEPTED: info.accepted_at,
        DeliveryStatus.PREPARING: _preparing_at(order),
        DeliveryStatus.READY: info.ready_at,
        DeliveryStatus.READY_FOR_PICKUP: info.ready_at,
        DeliveryStatus.OUT_FOR_DELIVERY: info.picked_up_at,
        DeliveryStatus.DELIVERED: info.delivered_at,
        DeliveryStatus.COLLECTED: info.delivered_at,
    }
    if info.delivery_status in _END_OF_JOURNEY:
        # Show how far it got, then how it ended.
        done = [step for step in steps if reached_at.get(step) is not None]
        rows = [{"key": step, "state": "done", "at": reached_at[step]} for step in done]
        rows.append({"key": info.delivery_status, "state": "current",
                     "at": order.cancelled_at or info.updated_at})
        return rows
    current = steps.index(info.delivery_status) if info.delivery_status in steps else -1
    rows = []
    for index, step in enumerate(steps):
        state = "done" if index < current else "current" if index == current else "pending"
        rows.append({"key": step, "state": state, "at": reached_at.get(step) if index <= current else None})
    return rows


def refund_state(order):
    """None when nothing was paid online; otherwise pending / refunded / failed
    (never "refunded" until Moyasar has confirmed it)."""
    if order.status != OrderStatus.CANCELLED or not order.bill_id:
        return None
    refunds = list(MoyasarRefund.objects.filter(payment__bill_id=order.bill_id))
    paid = MoyasarPayment.objects.filter(bill_id=order.bill_id, status="paid").exists()
    if not paid:
        return None
    if not refunds:
        return MoyasarRefund.PENDING
    if all(refund.status == MoyasarRefund.REFUNDED for refund in refunds):
        return MoyasarRefund.REFUNDED
    return MoyasarRefund.FAILED if any(refund.status == MoyasarRefund.FAILED for refund in refunds) \
        else MoyasarRefund.PENDING


def _lines(order):
    return [
        {
            "id": item.pk, "name_en": item.name_en_snapshot, "name_ar": item.name_ar_snapshot,
            "variant_en": item.variant_name_en_snapshot, "variant_ar": item.variant_name_ar_snapshot,
            "quantity": item.quantity, "unit_price": item.price_snapshot,
            "total": item.price_snapshot * item.quantity, "notes": item.notes,
        }
        for item in order.items.all() if item.status != OrderItemStatus.VOIDED
    ]


def _lines_for_cancelled(order):
    # A cancelled order's lines are voided; show what was ordered.
    return [
        {
            "id": item.pk, "name_en": item.name_en_snapshot, "name_ar": item.name_ar_snapshot,
            "variant_en": item.variant_name_en_snapshot, "variant_ar": item.variant_name_ar_snapshot,
            "quantity": item.quantity, "unit_price": item.price_snapshot,
            "total": item.price_snapshot * item.quantity, "notes": item.notes,
        }
        for item in order.items.all()
    ]


def _review(order):
    review = getattr(order, "review", None)  # reverse OneToOne; missing -> None
    if review is None:
        return None
    return {"id": review.pk, "rating": review.rating, "delivery_rating": review.delivery_rating,
            "comment": review.comment, "status": review.status, "owner_reply": review.owner_reply}


def app_order_payload(order, *, staff=False):
    """One order as the customer app sees it; `staff=True` adds what the
    delivery board needs (customer contact, rider, the cashier's deadline)."""
    info = order.delivery_info
    cancelled = order.status == OrderStatus.CANCELLED
    lines = _lines_for_cancelled(order) if cancelled else _lines(order)
    items_total = sum((line["total"] for line in lines), ZERO)
    fee = info.delivery_fee
    paid = sum((payment.amount for payment in order.payments.all()), ZERO)
    payload = {
        "id": order.pk,
        "order_number": order.order_number,
        "fulfillment": info.fulfillment,
        "delivery_status": info.delivery_status,
        "payment_choice": info.payment_choice,
        "payment_status": order.payment_status,
        "status": order.status,
        "items": lines,
        "items_total": items_total,
        "delivery_fee": fee,
        "total": items_total + fee,
        "paid": paid,
        "address": {
            "address_line": info.address_line, "building": info.building, "floor": info.floor,
            "apartment": info.apartment, "notes": info.notes,
            "latitude": info.latitude, "longitude": info.longitude,
        } if info.fulfillment == Fulfillment.DELIVERY else None,
        "distance_km": info.distance_km,
        "eta_minutes": info.eta_minutes,
        "accept_by": info.accept_by,
        "payment_due_by": info.payment_due_by,
        "steps": timeline(order),
        # Decided here so the app never has to guess:
        "can_cancel": info.delivery_status in (DeliveryStatus.AWAITING_PAYMENT, DeliveryStatus.PLACED)
        and order.status in (OrderStatus.OPEN, OrderStatus.PENDING_CASHIER),
        "can_pay": info.payment_choice == PaymentChoice.ONLINE
        and info.delivery_status == DeliveryStatus.AWAITING_PAYMENT and order.status == OrderStatus.OPEN,
        "refund": refund_state(order),
        "cancel_reason": order.cancel_reason if cancelled else "",
        "failure_reason": info.failure_reason,
        "rider": {"name": info.rider.name} if info.rider_id and info.delivery_status == DeliveryStatus.OUT_FOR_DELIVERY
        else None,
        "opened_at": order.opened_at,
        "branch": order.branch_id,
        "review": _review(order),
        "can_review": info.delivery_status in (DeliveryStatus.DELIVERED, DeliveryStatus.COLLECTED)
        and _review(order) is None,
    }
    if staff:
        payload.update({
            "customer": {"name": info.customer_name, "phone": info.customer_phone},
            "rider": {"id": info.rider_id, "name": info.rider.name} if info.rider_id else None,
            "assigned_cashier": order.assigned_cashier_id,
            "accepted_at": info.accepted_at,
            "picked_up_at": info.picked_up_at,
            "delivered_at": info.delivered_at,
        })
    return payload
