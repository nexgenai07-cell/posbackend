"""
Mobile-app orders from placing to delivery (docs/mobile-app-plan.md §6.3–§6.5).

An app order is an ordinary `orders.Order` (source = app, no table) plus one
`OrderDelivery`. It goes through the same kitchen, stock, billing and ZATCA
code as every other order; this module only adds what is different:

  * the server works out the fee and re-checks coverage inside the order's own
    transaction (the app's earlier answer is never trusted);
  * an order paid online reaches the cashier only once Moyasar's verified
    payment has been recorded (`release_after_payment`);
  * the cashier ACCEPTS (no waiter) or REJECTS; a reject, a time-out and a
    customer's cancel before accept all cancel the order and refund an online
    payment automatically;
  * a rider (or the cashier) moves it out for delivery and to delivered/failed.

Every amount, limit and deadline comes from the owner's DeliverySettings; this
file contains no numbers of its own.
"""

import hashlib
import json
import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings as django_settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import Staff, StaffRole
from customers.services import customer_for_account
from orders import billing, moyasar
from orders.models import (
    Bill,
    BillMethod,
    CustomerOrderSubmission,
    MoyasarPayment,
    MoyasarRefund,
    Order,
    OrderItemStatus,
    OrderSource,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
)
from orders.serializers import AddOrderItemSerializer
from orders.workflow import (
    queue_order_for_cashier,
    record_order_event,
    recompute_order_status_from_items,
    transition_order,
)
from realtime.publisher import publish_account_event, publish_event

from .models import (
    DeliveryStatus,
    DeliveryTick,
    Fulfillment,
    HoursScope,
    OrderDelivery,
    PaymentChoice,
)
from .services import (
    ZERO,
    check_serviceable,
    delivery_missing,
    get_settings,
    is_open,
    parse_coordinates,
    pickup_missing,
)

logger = logging.getLogger("delivery.orders")

_BEFORE_KITCHEN = (OrderStatus.OPEN, OrderStatus.PENDING_CASHIER, OrderStatus.AWAITING_WAITER, OrderStatus.CONFIRMED)
_FINAL = (DeliveryStatus.DELIVERED, DeliveryStatus.COLLECTED, DeliveryStatus.CANCELLED, DeliveryStatus.FAILED)
# Moves made by a person (rider/cashier) — the kitchen's own progress never overwrites them.
_PERSON_DRIVEN = (DeliveryStatus.OUT_FOR_DELIVERY,) + _FINAL

# error code for each way the coverage check can say no
_COVERAGE_ERRORS = {
    "out_of_range": "error.outOfDeliveryRange",
    "area_not_served": "error.areaNotServed",
    "closed": "error.deliveryClosed",
    "paused": "error.deliveryPaused",
    "not_configured": "error.deliveryNotConfigured",
    "delivery_disabled": "error.deliveryDisabled",
    "below_minimum": "error.belowMinimumOrder",
}


class OrderRefused(Exception):
    """A refusal the API reports as {"error": code, **extra} with `status_code`."""

    def __init__(self, code, status_code=409, **extra):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.extra = extra


# -- small helpers -------------------------------------------------------------


def _items_total(order):
    return sum(
        (item.price_snapshot * item.quantity for item in order.items.all() if item.status != OrderItemStatus.VOIDED),
        ZERO,
    )


def _paid(order):
    return sum((payment.amount for payment in order.payments.all()), ZERO)


def _account_id(order):
    return order.customer.account_id if order.customer_id else None


def _staff_notify(order, event, roles, **extra):
    from orders.views import _notify_role_staff  # the existing staff fan-out

    _notify_role_staff(order, event, roles, None, **extra)


def _customer_notify(order, **extra):
    info = order.delivery_info
    from notifications.push import push_order_update
    push_order_update(order)
    publish_account_event(_account_id(order), "order:updated", {
        "order_id": order.pk, "order_number": order.order_number, "status": order.status,
        "delivery_status": info.delivery_status, **extra,
    })
    publish_event(order.branch_id, "delivery:updated", order.pk)


def _request_hash(account, data, lines):
    payload = {
        "account": account.pk, "fulfillment": data["fulfillment"], "payment": data["payment_choice"],
        "branch": data.get("branch"), "address": data.get("address"), "area": data.get("area"),
        "lat": str(data.get("latitude")), "lng": str(data.get("longitude")), "line": data.get("address_line"),
        "items": lines,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


# -- creating an order ---------------------------------------------------------


def _resolve_address(account, data):
    """(lat, lng, snapshot dict) for a delivery, from a saved address or the fields sent."""
    fields = {key: data.get(key, "") or "" for key in ("address_line", "building", "floor", "apartment", "notes")}
    area_id = data.get("area")
    latitude, longitude = data.get("latitude"), data.get("longitude")
    if data.get("address"):
        saved = account.addresses.filter(pk=data["address"]).first()
        if saved is None:
            raise OrderRefused("error.addressNotFound", 404)
        latitude, longitude, area_id = saved.latitude, saved.longitude, area_id or saved.area_id
        fields = {key: getattr(saved, key) for key in fields}
    lat, lng = parse_coordinates(latitude, longitude)
    if not fields["address_line"]:
        raise OrderRefused("error.addressRequired", 400)
    return lat, lng, area_id, fields


def create_app_order(account, data):
    """
    Place an order for `account`. Returns (order, created); created is False
    when the same request_id was already placed (a retry), which returns the
    original order instead of making a second one.

    Must run inside one transaction (the view wraps it): any refusal raises and
    rolls everything back, including the lines already added.
    """
    from .services import resolve_public_branch

    key = f"app-{account.pk}-{data['request_id']}"[:128]
    lines = list(data["items"])
    request_hash = _request_hash(account, data, lines)
    previous = CustomerOrderSubmission.objects.select_for_update().filter(idempotency_key=key).first()
    if previous is not None:
        if previous.request_hash != request_hash:
            raise OrderRefused("error.idempotencyKeyConflict", 409)
        return previous.order, False

    if account.is_blocked:
        raise OrderRefused("error.accountBlocked", 403)
    now = timezone.now()
    fulfillment = data["fulfillment"]
    choice = data["payment_choice"]
    address = {"address_line": "", "building": "", "floor": "", "apartment": "", "notes": ""}
    lat = lng = area_id = None

    if fulfillment == Fulfillment.DELIVERY:
        lat, lng, area_id, address = _resolve_address(account, data)
        # Which branch serves this address? (The authoritative check, with the
        # basket, runs again below once the lines are in.)
        first = check_serviceable(lat, lng, area_id=area_id, now=now)
        if first.branch_id is None or first.reason in ("delivery_disabled", "not_configured", "paused", "closed",
                                                        "out_of_range", "area_not_served"):
            raise OrderRefused(_COVERAGE_ERRORS.get(first.reason, "error.outOfDeliveryRange"), 409)
        branch = first.branch_id
        from branches.models import Branch
        branch = Branch.objects.get(pk=branch)
    else:
        branch = resolve_public_branch(data.get("branch"))
        if branch is None:
            raise OrderRefused("error.noBranch", 404)

    s = get_settings(branch)
    if fulfillment == Fulfillment.PICKUP:
        if not s.pickup_enabled:
            raise OrderRefused("error.pickupDisabled", 409)
        if pickup_missing(s, branch):
            raise OrderRefused("error.pickupNotConfigured", 409)
        if not is_open(branch, HoursScope.RESTAURANT, now):
            raise OrderRefused("error.pickupClosed", 409)
    if choice == PaymentChoice.COD and not s.cod_enabled:
        raise OrderRefused("error.codNotAllowed", 409)
    if choice == PaymentChoice.ONLINE:
        if not s.online_payment_enabled:
            raise OrderRefused("error.onlinePaymentDisabled", 409)
        if not moyasar.is_configured():
            raise OrderRefused("error.paymentsNotConfigured", 503)

    customer = customer_for_account(branch, account, account.name)
    order = Order.objects.create(branch=branch, customer=customer, source=OrderSource.APP)
    record_order_event(order, None, "order_created", details={"source": OrderSource.APP})
    for line in lines:
        serializer = AddOrderItemSerializer(data=line, context={"order": order, "merge_pending": True})
        serializer.is_valid(raise_exception=True)
        serializer.save()
    order = Order.objects.prefetch_related("items", "payments").get(pk=order.pk)
    subtotal = _items_total(order)
    if subtotal <= ZERO:
        raise OrderRefused("error.itemsRequired", 400)

    fee, distance, eta, area = ZERO, None, None, None
    if fulfillment == Fulfillment.DELIVERY:
        result = check_serviceable(lat, lng, branch=branch, area_id=area_id, subtotal=subtotal, now=now)
        if not result.serviceable:
            extra = {"min_order_amount": str(result.min_order_amount)} if result.reason == "below_minimum" else {}
            raise OrderRefused(_COVERAGE_ERRORS.get(result.reason, "error.outOfDeliveryRange"), 409, **extra)
        fee, distance, eta, area = result.fee, result.distance_km, result.eta_minutes, result.area_id

    total = subtotal + fee
    if choice == PaymentChoice.COD:
        # The first order of an account has its own (usually lower) cap.
        had_before = Order.objects.filter(customer__account=account, source=OrderSource.APP).exclude(
            status=OrderStatus.CANCELLED).exclude(pk=order.pk).exists()
        limit = s.cod_max_amount if had_before else s.cod_max_amount_first_order
        if limit is None or total > limit:
            raise OrderRefused("error.codLimitExceeded", 409, limit=str(limit) if limit is not None else None)

    info = OrderDelivery.objects.create(
        order=order, fulfillment=fulfillment, payment_choice=choice,
        delivery_status=DeliveryStatus.AWAITING_PAYMENT if choice == PaymentChoice.ONLINE else DeliveryStatus.PLACED,
        customer_name=account.name, customer_phone=account.phone, latitude=lat, longitude=lng,
        area_id=area, distance_km=distance, delivery_fee=fee, eta_minutes=eta, placed_at=now, **address,
    )
    order.delivery_info = info
    CustomerOrderSubmission.objects.create(idempotency_key=key, request_hash=request_hash, order=order)
    customer.last_order_at = now
    customer.save(update_fields=["last_order_at", "updated_at"])

    if choice == PaymentChoice.ONLINE:
        info.payment_due_by = now + timedelta(minutes=s.online_payment_window_minutes)
        info.save(update_fields=["payment_due_by", "updated_at"])
        order.bill = Bill.objects.create(branch=branch, table=None, customer=customer)
        order.save(update_fields=["bill", "updated_at"])
        record_order_event(order, None, "awaiting_online_payment", details={"due_by": info.payment_due_by.isoformat()})
    else:
        release_to_cashier(order, s, paid_online=False, now=now)
    return Order.objects.get(pk=order.pk), True


def release_to_cashier(order, s, *, paid_online, now=None):
    """The order is real (cash chosen, or its online payment confirmed): put it
    in front of the cashier, or accept it at once if the owner turned that on."""
    now = now or timezone.now()
    info = order.delivery_info
    items = [{"id": i.pk, "name": i.name_en_snapshot, "quantity": i.quantity}
             for i in order.items.exclude(status=OrderItemStatus.VOIDED)]
    queue_order_for_cashier(order, None, "app_order_placed", details={
        "items": items, "actor_role": "customer", "payment": info.payment_choice, "paid_online": paid_online,
    })
    info.delivery_status = DeliveryStatus.PLACED
    info.placed_at = info.placed_at or now
    # Deadlines first: if auto-accept cannot go through (e.g. stock ran out),
    # the order simply waits for the cashier and these are what time it out.
    if s.cashier_accept_timeout_minutes:
        timeout = timedelta(minutes=s.cashier_accept_timeout_minutes)
        info.accept_by = now + timeout
        info.manager_alert_at = now + timeout / 2
    info.save()

    if s.auto_accept_app_orders and (paid_online or not s.auto_accept_only_if_paid_online):
        try:
            with transaction.atomic():
                accept_order(order, None, auto=True)
            return
        except OrderRefused as exc:
            logger.warning("Auto-accept of order %s failed (%s); leaving it for the cashier", order.pk, exc.code)
    _staff_notify(order, "order:cashier_review", {StaffRole.CASHIER}, items=items)
    _staff_notify(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER})
    _customer_notify(order)


def release_after_payment(bill_id):
    """Called after a payment was recorded (orders/billing.mark_bill_paid):
    every app order on that bill still waiting for money now goes to the cashier."""
    for order_id in Order.objects.filter(bill_id=bill_id, source=OrderSource.APP).values_list("pk", flat=True):
        with transaction.atomic():
            # Order.customer is nullable (SET_NULL), so select_related("customer")
            # would make this a LEFT OUTER JOIN — Postgres refuses FOR UPDATE on
            # the nullable side of one ("FOR UPDATE cannot be applied to the
            # nullable side of an outer join"). Order.branch is not nullable, so
            # it alone is safe to eager-load here (see the same reasoning next to
            # orders/billing.py's mark_bill_paid, which hit this first).
            order = Order.objects.select_for_update().select_related("branch").get(pk=order_id)
            info = getattr(order, "delivery_info", None)
            if (info is None or info.delivery_status != DeliveryStatus.AWAITING_PAYMENT
                    or order.payment_status != PaymentStatus.PAID or order.status != OrderStatus.OPEN):
                continue
            release_to_cashier(order, get_settings(order.branch), paid_online=True)


# -- cashier decisions ---------------------------------------------------------


def accept_order(order, actor, *, auto=False):
    """The cashier accepts: confirm and send straight to the kitchen (no waiter)."""
    from inventory.services import ProductStockUnavailable
    from orders.views import _dispatch_confirmed_order, _notify_kitchen

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        info = getattr(order, "delivery_info", None)
        if order.source != OrderSource.APP or info is None or order.status != OrderStatus.PENDING_CASHIER:
            raise OrderRefused("error.orderNotAwaitingCashier", 409)
        extra = {"assigned_cashier": actor} if actor is not None else {}
        transition_order(order, OrderStatus.CONFIRMED, actor, "app_order_accepted",
                         details={"auto": auto}, extra_fields=extra)
        try:
            error, fired = _dispatch_confirmed_order(order, actor)
        except ProductStockUnavailable:
            transaction.set_rollback(True)
            raise OrderRefused("error.productUnavailable", 409)
        if error is not None:
            transaction.set_rollback(True)
            raise OrderRefused((error.data or {}).get("error", "error.orderTransitionInvalid"), 409)
        info = OrderDelivery.objects.get(pk=info.pk)
        info.accepted_at = timezone.now()
        info.accept_by = None
        info.manager_alert_at = None
        info.save(update_fields=["accepted_at", "accept_by", "manager_alert_at", "updated_at"])
        order.delivery_info = info
        _notify_kitchen(order, "order:kitchen_new", actor.pk if actor else None, fired)
    _staff_notify(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER})
    _customer_notify(order)
    return order


def reject_order(order, actor, reason):
    return cancel_app_order(order, actor=actor, reason=reason, event="app_order_rejected", by="cashier")


def cancel_by_customer(order, account):
    """Allowed only before the cashier accepts."""
    with transaction.atomic():
        # Order.customer is nullable: select_related("customer") + select_for_update()
        # is a LEFT OUTER JOIN under FOR UPDATE, which Postgres refuses. See the note
        # by release_after_payment above.
        order = Order.objects.select_for_update().get(pk=order.pk)
        info = getattr(order, "delivery_info", None)
        if order.customer is None or order.customer.account_id != account.pk or info is None:
            raise OrderRefused("error.notFound", 404)
        if info.delivery_status not in (DeliveryStatus.AWAITING_PAYMENT, DeliveryStatus.PLACED) \
                or order.status not in (OrderStatus.OPEN, OrderStatus.PENDING_CASHIER):
            raise OrderRefused("error.cancelNotAllowed", 409)
        return cancel_app_order(order, actor=None, reason="customer_cancelled", event="app_order_cancelled", by="customer")


def cancel_app_order(order, *, actor, reason, event, by):
    """Cancel an app order that has not reached the kitchen, void its lines,
    reverse the invoice if one was issued and refund an online payment."""
    with transaction.atomic():
        # See the note by release_after_payment above: Order.customer is nullable,
        # so it cannot be in select_related() under select_for_update() on Postgres.
        order = Order.objects.select_for_update().select_related("branch").get(pk=order.pk)
        if order.status == OrderStatus.CANCELLED:
            return order  # idempotent
        if order.source != OrderSource.APP or order.status not in _BEFORE_KITCHEN:
            raise OrderRefused("error.orderAlreadyInKitchen", 409)
        paid = _paid(order)
        total = _items_total(order) + (order.delivery_info.delivery_fee if hasattr(order, "delivery_info") else ZERO)
        transition_order(
            order, OrderStatus.CANCELLED, actor, event,
            details={"reason": reason, "total": str(total), "refund": str(paid) if paid else "", "actor_role": by},
            extra_fields={
                "cancelled_at": timezone.now(), "cancel_reason": reason[:500], "cancelled_by": actor,
                "cancelled_from_status": order.status, "cancelled_total": total,
                "refunded_amount": paid if paid else None,
            },
        )
        order.items.exclude(status=OrderItemStatus.VOIDED).update(status=OrderItemStatus.VOIDED)
        if order.bill_id:
            billing.close_app_bill(order.bill_id)
        if paid:
            from zatca import pos as zatca_pos
            zatca_pos.order_cancelled(order.pk, actor=actor)
            order_pk = order.pk
            # After commit: never call the gateway from inside the transaction.
            transaction.on_commit(lambda: refund_after_cancel(order_pk))
    order = Order.objects.select_related("customer", "branch").get(pk=order.pk)
    _staff_notify(order, "order:cancelled", {StaffRole.CASHIER, StaffRole.OWNER, StaffRole.MANAGER})
    _customer_notify(order, reason=reason)
    return order


# -- refunds -------------------------------------------------------------------


def refund_after_cancel(order_id):
    """Start (or resume) the full refund of every online payment of this order."""
    order = Order.objects.filter(pk=order_id).first()
    if order is None or order.source != OrderSource.APP or not order.bill_id:
        return
    for payment in MoyasarPayment.objects.filter(bill_id=order.bill_id, status="paid"):
        refund, _created = MoyasarRefund.objects.get_or_create(
            payment=payment, defaults={"amount_halalas": payment.amount_halalas})
        attempt_refund(refund.pk)


def attempt_refund(refund_id):
    """One try at refunding. The row is locked for the whole attempt so two
    workers can never both call Moyasar for the same payment, and Moyasar is
    asked what became of the payment first, so an earlier success whose answer
    was lost is recorded instead of refunded twice."""
    with transaction.atomic():
        refund = MoyasarRefund.objects.select_for_update().select_related("payment").get(pk=refund_id)
        if refund.status == MoyasarRefund.REFUNDED:
            return refund
        refund.attempts += 1
        payment_id = refund.payment.payment_id
        try:
            current = moyasar.fetch_payment(payment_id)
            if current.get("status") == "refunded" or int(current.get("refunded") or 0) >= refund.amount_halalas:
                refund.status = MoyasarRefund.REFUNDED
            else:
                result = moyasar.refund_payment(payment_id, refund.amount_halalas)
                refund.status = MoyasarRefund.REFUNDED
                refund.refund_id = str(result.get("id", ""))[:64]
            refund.error = ""
        except (moyasar.MoyasarUnreachable, moyasar.MoyasarNotConfigured,
                moyasar.MoyasarRefundRejected, moyasar.MoyasarPaymentNotFound) as exc:
            refund.status = MoyasarRefund.FAILED
            refund.error = str(exc)[:255]
            logger.error("Refund of Moyasar payment %s failed: %s", payment_id, exc)
        refund.save()
    if refund.status == MoyasarRefund.FAILED:
        order = Order.objects.filter(bill__moyasar_payments=refund.payment).first()
        if order is not None:
            _staff_notify(order, "order:refund_failed", {StaffRole.OWNER, StaffRole.MANAGER}, error=refund.error)
    return refund


# -- paying online -------------------------------------------------------------


def start_online_payment(order, callback_url=""):
    """What the app needs to take the card payment. The amount is the server's
    own figure for what is outstanding; the app is never asked for one."""
    info = order.delivery_info
    if info.payment_choice != PaymentChoice.ONLINE:
        raise OrderRefused("error.orderNotOnline", 409)
    if info.delivery_status != DeliveryStatus.AWAITING_PAYMENT or order.status != OrderStatus.OPEN:
        raise OrderRefused("error.orderNotAwaitingPayment", 409)
    if not moyasar.is_configured():
        raise OrderRefused("error.paymentsNotConfigured", 503)
    with transaction.atomic():
        bill = Bill.objects.select_for_update().get(pk=order.bill_id)
        try:
            billing.request_prepayment(bill, BillMethod.ONLINE)
        except billing.BillTransitionError as exc:
            raise OrderRefused(exc.code, 409)
        due = billing.amount_outstanding(bill)
    return {
        "publishable_key": moyasar.publishable_key(),
        "amount_halalas": billing.to_halalas(due),
        "currency": django_settings.BILL_CURRENCY,
        "description": order.order_number,
        "callback_url": callback_url,
        "metadata": {"bill_id": bill.pk, "payment_request_at": bill.pay_requested_at.isoformat(),
                     "order_id": order.pk},
        "due_by": info.payment_due_by,
    }


def verify_online_payment(order, payment_id):
    """Ask Moyasar (never the app) whether this payment is paid and for this
    order's bill, then settle through the one atomic path. Returns the outcome."""
    payload = moyasar.fetch_payment(payment_id)  # moyasar.* exceptions are mapped by the view
    try:
        named = int((payload.get("metadata") or {}).get("bill_id"))
    except (TypeError, ValueError):
        named = None
    if named is None or named != order.bill_id:
        raise OrderRefused("error.paymentVerificationFailed", 400)
    if payload.get("status") != "paid":
        return "failed"
    outcome, _bill = billing.mark_bill_paid(order.bill_id, BillMethod.ONLINE, moyasar=payload)
    return outcome


# -- delivery -------------------------------------------------------------------


def _locked(order_id):
    # See the note by release_after_payment above: Order.customer is nullable,
    # so it cannot be in select_related() under select_for_update() on Postgres.
    # This helper backs every delivery-board action (assign/accept/reject/
    # out-for-delivery/delivered/collected/failed), so this bug reached all of them.
    order = Order.objects.select_for_update().select_related("branch").get(pk=order_id)
    info = getattr(order, "delivery_info", None)
    if order.source != OrderSource.APP or info is None:
        raise OrderRefused("error.notFound", 404)
    return order, info


def assign_rider(order, rider_id, actor):
    with transaction.atomic():
        order, info = _locked(order.pk)
        if info.fulfillment != Fulfillment.DELIVERY:
            raise OrderRefused("error.notADelivery", 409)
        if info.delivery_status in _FINAL:
            raise OrderRefused("error.orderAlreadyClosed", 409)
        rider = Staff.objects.filter(pk=rider_id, branch_id=order.branch_id, role=StaffRole.RIDER, is_active=True).first()
        if rider is None:
            raise OrderRefused("error.riderInvalid", 400)
        previous = info.rider_id
        info.rider = rider
        info.save(update_fields=["rider", "updated_at"])
        record_order_event(order, actor, "rider_assigned", details={"from": previous, "to": rider.pk})
    from realtime.publisher import publish_staff_event
    publish_staff_event(rider.pk, "order:rider_assigned", {"order_id": order.pk, "order_number": order.order_number})
    _customer_notify(order)
    return order


def mark_out_for_delivery(order, actor):
    with transaction.atomic():
        order, info = _locked(order.pk)
        if info.fulfillment != Fulfillment.DELIVERY or info.delivery_status != DeliveryStatus.READY:
            raise OrderRefused("error.orderTransitionInvalid", 409)
        if info.rider_id is None and actor.role == StaffRole.RIDER:
            info.rider = actor
        info.delivery_status = DeliveryStatus.OUT_FOR_DELIVERY
        info.picked_up_at = timezone.now()
        info.save(update_fields=["delivery_status", "picked_up_at", "rider", "updated_at"])
        record_order_event(order, actor, "out_for_delivery", details={"rider": info.rider_id})
    _customer_notify(order)
    return order


def _serve_and_settle(order, info, actor, cash_tendered):
    """Everything handed over: serve the lines, take the cash if it is cash, mark paid."""
    order.items.exclude(status=OrderItemStatus.VOIDED).update(status=OrderItemStatus.SERVED)
    order = Order.objects.select_for_update().get(pk=order.pk)
    recompute_order_status_from_items(order, actor, event="handed_over")
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.payment_status != PaymentStatus.PAID:
        collect_cash(order, actor, cash_tendered)
    elif order.status == OrderStatus.SERVED:
        transition_order(order, OrderStatus.PAID, actor, "handed_over_paid",
                         extra_fields={"payment_status": PaymentStatus.PAID})
    if order.bill_id:
        billing.close_app_bill(order.bill_id)
    return Order.objects.select_related("customer", "branch").get(pk=order.pk)


def mark_delivered(order, actor, cash_tendered=None):
    with transaction.atomic():
        order, info = _locked(order.pk)
        if info.fulfillment != Fulfillment.DELIVERY or info.delivery_status != DeliveryStatus.OUT_FOR_DELIVERY:
            raise OrderRefused("error.orderTransitionInvalid", 409)
        order = _serve_and_settle(order, info, actor, cash_tendered)
        OrderDelivery.objects.filter(pk=info.pk).update(
            delivery_status=DeliveryStatus.DELIVERED, delivered_at=timezone.now(), updated_at=timezone.now())
        record_order_event(order, actor, "delivered")
        order.delivery_info = OrderDelivery.objects.get(pk=info.pk)
    _customer_notify(order)
    return order


def mark_collected(order, actor, cash_tendered=None):
    with transaction.atomic():
        order, info = _locked(order.pk)
        if info.fulfillment != Fulfillment.PICKUP or info.delivery_status != DeliveryStatus.READY_FOR_PICKUP:
            raise OrderRefused("error.orderTransitionInvalid", 409)
        order = _serve_and_settle(order, info, actor, cash_tendered)
        OrderDelivery.objects.filter(pk=info.pk).update(
            delivery_status=DeliveryStatus.COLLECTED, delivered_at=timezone.now(), updated_at=timezone.now())
        record_order_event(order, actor, "collected")
        order.delivery_info = OrderDelivery.objects.get(pk=info.pk)
    _customer_notify(order)
    return order


def mark_failed(order, actor, reason):
    with transaction.atomic():
        order, info = _locked(order.pk)
        if info.delivery_status != DeliveryStatus.OUT_FOR_DELIVERY:
            raise OrderRefused("error.orderTransitionInvalid", 409)
        OrderDelivery.objects.filter(pk=info.pk).update(
            delivery_status=DeliveryStatus.FAILED, failure_reason=reason[:255], updated_at=timezone.now())
        record_order_event(order, actor, "delivery_failed", details={"reason": reason})
        order.delivery_info = OrderDelivery.objects.get(pk=info.pk)
    # The food was made and, if paid online, the money is held: a manager decides
    # (refund / cancel) through the normal cancel screen.
    _staff_notify(order, "order:delivery_failed", {StaffRole.OWNER, StaffRole.MANAGER}, reason=reason)
    _customer_notify(order, reason=reason)
    return order


def collect_cash(order, actor, cash_tendered=None):
    """Cash taken at the door (or the counter): one Payment for what is still
    owed, the order marked paid, the tax invoice issued. Idempotent per order."""
    key = f"cod-order-{order.pk}"
    existing = Payment.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return existing
    due = billing.order_due(order)
    if due <= ZERO:
        return None
    change = None
    if cash_tendered is not None:
        cash_tendered = Decimal(str(cash_tendered))
        if cash_tendered < due:
            raise OrderRefused("error.cashShort", 409)
        change = cash_tendered - due
    payment = Payment.objects.create(
        order=order, idempotency_key=key, amount=due, method=PaymentMethod.CASH,
        cash_tendered=cash_tendered, change_given=change,
    )
    extra = {"payment_status": PaymentStatus.PAID}
    if order.status == OrderStatus.SERVED:
        transition_order(order, OrderStatus.PAID, actor, "payment_completed",
                         details={"payment_id": payment.pk, "paid_total": str(due)}, extra_fields=extra)
    else:
        order.payment_status = PaymentStatus.PAID
        order.save(update_fields=["payment_status", "updated_at"])
    from zatca import pos as zatca_pos
    zatca_pos.orders_paid(
        [order.pk], actor=actor,
        cash={"tendered": cash_tendered, "change": change} if cash_tendered is not None else None,
    )
    return payment


# -- following the kitchen -----------------------------------------------------


def sync_delivery_status(order):
    """Called from transition_order for every app order: keep the customer's
    status in step with the order's. Statuses a person sets (out for delivery,
    delivered, failed...) are never overwritten by the kitchen's progress."""
    info = getattr(order, "delivery_info", None)
    if info is None:
        return
    status = order.status
    if status == OrderStatus.CANCELLED:
        target = DeliveryStatus.CANCELLED
    elif info.delivery_status in _PERSON_DRIVEN:
        return
    elif status == OrderStatus.PENDING_CASHIER:
        target = DeliveryStatus.PLACED
    elif status in (OrderStatus.CONFIRMED, OrderStatus.SENT):
        target = DeliveryStatus.ACCEPTED
    elif status == OrderStatus.PREPARING:
        target = DeliveryStatus.PREPARING
    elif status == OrderStatus.READY:
        target = (DeliveryStatus.READY_FOR_PICKUP if info.fulfillment == Fulfillment.PICKUP
                  else DeliveryStatus.READY)
    else:
        return
    if target == info.delivery_status:
        return
    info.delivery_status = target
    fields = ["delivery_status", "updated_at"]
    if target in (DeliveryStatus.READY, DeliveryStatus.READY_FOR_PICKUP) and info.ready_at is None:
        info.ready_at = timezone.now()
        fields.append("ready_at")
    info.save(update_fields=fields)
    order.delivery_info = info
    publish_account_event(_account_id(order), "order:updated", {
        "order_id": order.pk, "order_number": order.order_number, "status": order.status,
        "delivery_status": target,
    })
    publish_event(order.branch_id, "delivery:updated", order.pk)
    from notifications.push import push_order_update
    push_order_update(order)


# -- the scheduler's job ---------------------------------------------------------


def run_tick(now=None):
    """
    What `manage.py delivery_tick` does each time the OS scheduler runs it
    (the repo has no task queue, by design — M0 F7). Idempotent: running it
    twice, or two copies at once, never double-cancels or double-refunds.
    """
    now = now or timezone.now()
    DeliveryTick.objects.update_or_create(pk=1, defaults={"last_run_at": now})
    counts = {"alerted": 0, "timed_out": 0, "payment_expired": 0, "late_payment_refunds": 0, "refund_retries": 0,
              "review_requests": 0}

    waiting = OrderDelivery.objects.filter(
        delivery_status=DeliveryStatus.PLACED, order__status=OrderStatus.PENDING_CASHIER)
    for info in waiting.filter(manager_alert_at__lte=now, manager_alerted_at__isnull=True).select_related("order"):
        # Half of the owner's accept time has passed with no decision: tell the managers once.
        if OrderDelivery.objects.filter(pk=info.pk, manager_alerted_at__isnull=True).update(manager_alerted_at=now):
            _staff_notify(info.order, "order:accept_overdue", {StaffRole.OWNER, StaffRole.MANAGER},
                          accept_by=info.accept_by.isoformat() if info.accept_by else None)
            counts["alerted"] += 1
    for info in waiting.filter(accept_by__lte=now).select_related("order"):
        try:
            cancel_app_order(info.order, actor=None, reason="accept_timeout", event="app_order_timed_out", by="system")
            counts["timed_out"] += 1
        except OrderRefused:
            continue
    for info in OrderDelivery.objects.filter(
            delivery_status=DeliveryStatus.AWAITING_PAYMENT, payment_due_by__lte=now).select_related("order"):
        try:
            cancel_app_order(info.order, actor=None, reason="payment_expired", event="app_order_payment_expired",
                             by="system")
            counts["payment_expired"] += 1
        except OrderRefused:
            continue

    # Money that arrived for an order we had already cancelled (e.g. the card
    # was charged just after the payment window closed) goes straight back.
    stray = MoyasarPayment.objects.filter(
        bill__orders__source=OrderSource.APP, bill__orders__status=OrderStatus.CANCELLED, refund__isnull=True,
    ).distinct()
    for payment in stray:
        refund, _ = MoyasarRefund.objects.get_or_create(payment=payment, defaults={"amount_halalas": payment.amount_halalas})
        attempt_refund(refund.pk)
        counts["late_payment_refunds"] += 1

    for refund in MoyasarRefund.objects.exclude(status=MoyasarRefund.REFUNDED):
        attempt_refund(refund.pk)
        counts["refund_retries"] += 1
    counts["review_requests"] = send_review_requests(now)
    return counts


def send_review_requests(now):
    """Ask delivered customers to review, N minutes after delivery, where N is the owner's own
    setting (`review_request_delay_minutes`). A branch with it empty sends nothing."""
    from notifications.push import push_review_request
    from .models import DeliverySettings

    sent = 0
    for settings_row in DeliverySettings.objects.filter(review_request_delay_minutes__gt=0):
        due_before = now - timedelta(minutes=settings_row.review_request_delay_minutes)
        waiting = OrderDelivery.objects.filter(
            order__branch_id=settings_row.branch_id, delivery_status__in=(DeliveryStatus.DELIVERED, DeliveryStatus.COLLECTED),
            delivered_at__lte=due_before, review_requested_at__isnull=True, order__review__isnull=True,
        ).select_related("order__customer")
        for info in waiting:
            # Claim first: two overlapping ticks never ask twice.
            if OrderDelivery.objects.filter(pk=info.pk, review_requested_at__isnull=True).update(review_requested_at=now):
                push_review_request(info.order)
                sent += 1
    return sent


def overdue_count(now=None):
    """Orders still waiting past a deadline: the sign that the scheduler has stopped."""
    now = now or timezone.now()
    return (OrderDelivery.objects.filter(delivery_status=DeliveryStatus.PLACED, accept_by__lte=now,
                                         order__status=OrderStatus.PENDING_CASHIER).count()
            + OrderDelivery.objects.filter(delivery_status=DeliveryStatus.AWAITING_PAYMENT,
                                           payment_due_by__lte=now).count())
