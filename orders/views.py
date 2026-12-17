from common.pagination import ListMetadataMixin
from decimal import Decimal
from datetime import datetime, time, timedelta
import hashlib
import json
import uuid
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import status
from rest_framework.generics import GenericAPIView, ListAPIView, RetrieveAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.response import Response
from rest_framework.views import APIView

from rest_framework.permissions import AllowAny

from accounts.models import Staff, StaffRole
from accounts.permissions import (
    IsCashierStaff, IsKitchenLead, IsKitchenStaff, IsOrderStaff, IsPOSStaff, IsStationRouter, IsWaiterStaff,
)
from catalog.services import is_available_today
from common.geofence import validate_branch_location
from common.throttles import FailedLookupLimiter
from customers.models import Customer
from customers.services import find_or_create_customer
from inventory.services import ProductStockUnavailable, check_product_stock, deduct_stock_for_order_items
from inventory.models import StockMovement, StockMovementReason
from kitchen.models import KitchenStation
from kitchen.routing import can_cook, can_run_kitchen, cookable_station_ids, fire_items, kitchen_recipient_ids, move_line, station_scope
from tables.models import Table
from tables.services import parse_qr_payload

from realtime.publisher import publish_staff_event

from .models import CustomerOrderSubmission, Order, OrderHistory, OrderItem, OrderItemStatus, OrderSource, OrderStatus, Payment, PaymentStatus
from .serializers import (
    AddOrderItemSerializer,
    OrderItemSerializer,
    OrderHistorySerializer,
    KitchenTicketOrderSerializer,
    OrderSerializer,
    PaymentSerializer,
    PublicOrderSerializer,
    RecordPaymentSerializer,
    additional_batch_item_ids,
)
from .billing import delete_if_draft, free_table_if_nothing_on_it
from .charges import delivery_fee
from .services import BillLocked, get_or_create_open_order
from .codes import resolve_order_code
from .workflow import (
    InvalidOrderTransition,
    TERMINAL_ORDER_STATUSES,
    queue_order_for_cashier,
    recompute_order_status_from_items,
    record_order_event,
    reopen_paid_order_for_items,
    transition_order,
)

_TERMINAL_STATUSES = tuple(TERMINAL_ORDER_STATUSES)


def _closed_order_response(order):
    """None if the order is still open for changes, else the 409 to return."""
    if order.status in _TERMINAL_STATUSES:
        return Response({"error": "error.orderClosed"}, status=status.HTTP_409_CONFLICT)
    return None


def _bill_locked_response():
    """409 for "this table has asked to pay, so nothing new goes on the bill".

    Distinct from error.orderClosed: the order itself may be perfectly open,
    it is the *bill* that is locked, and the fix is a cashier reopening it
    (POST /api/bills/<id>/reopen/) rather than starting a new order."""
    return Response({"error": "error.billLocked"}, status=status.HTTP_409_CONFLICT)


def _locked_bill_for_order(order, actor=None):
    """
    The order's bill if staff may NOT add to it, else None.

    Two different situations, deliberately treated differently:

      pay_requested  a new line cancels the old request before the amount can
                     change, and notifies the cashier queue.

      paid           the money is in, but the table has not been released and
                     the guest has ordered a coffee. Staff may add: the bill
                     reopens and the guest pays the difference. Blocking here
                     would force a void-and-rekey for one extra item.

    `closed` means the table is already released, so that is blocked too.
    """
    from .billing import reopen_bill, reopen_for_additional_items
    from .models import BillStatus

    if order.bill_id is None:
        return None
    bill = order.bill
    if bill.status == BillStatus.OPEN:
        return None
    if bill.status == BillStatus.PAY_REQUESTED:
        reopen_bill(bill, actor=actor, reason="additional_items")
        return None
    if bill.status == BillStatus.PAID:
        reopen_for_additional_items(bill, actor=actor)
        return None
    return bill


def _order_queryset():
    # The lines carry what OrderItemSerializer.route_station reads, so the
    # cashier's "goes to BBQ" costs no query per line.
    items = OrderItem.objects.select_related(
        "station", "started_by", "product__station", "product__category__station",
    )
    return Order.objects.select_related(
        "table", "customer", "staff", "assigned_cashier", "assigned_waiter", "waiter_confirmed_by"
    ).prefetch_related(
        Prefetch("items", queryset=items), "payments",
        Prefetch("history", queryset=OrderHistory.objects.select_related("actor")),
    )


def _filter_opened_between(qs, request):
    """Apply ?from=YYYY-MM-DD&to=YYYY-MM-DD (inclusive, in the branch's own
    timezone) to opened_at. A malformed date matches nothing rather than
    silently returning everything."""
    date_from = request.query_params.get("from")
    date_to = request.query_params.get("to")
    if not (date_from or date_to):
        return qs
    try:
        branch_tz = ZoneInfo(request.user.branch.timezone)
        start_day = parse_date(date_from) if date_from else None
        end_day = parse_date(date_to) if date_to else None
        if (date_from and start_day is None) or (date_to and end_day is None):
            return qs.none()
        if start_day:
            qs = qs.filter(opened_at__gte=datetime.combine(start_day, time.min, tzinfo=branch_tz))
        if end_day:
            qs = qs.filter(opened_at__lt=datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=branch_tz))
    except (ZoneInfoNotFoundError, ValueError):
        return qs.none()
    return qs


def _get_table_or_404(pk, branch):
    return get_object_or_404(Table, pk=pk, branch=branch)


def _get_order_or_404(pk, branch):
    """Every order lookup is scoped to the requester's branch — an owner of
    branch A must never be able to read or mutate branch B's orders just by
    guessing an id."""
    return get_object_or_404(_order_queryset(), pk=pk, branch=branch)


def _transition_or_conflict(order, to_status, actor, event, *, details=None, extra_fields=None):
    try:
        transition_order(order, to_status, actor, event, details=details, extra_fields=extra_fields)
    except InvalidOrderTransition:
        return Response(
            {"error": "error.orderTransitionInvalid", "status": order.status, "requested": to_status},
            status=status.HTTP_409_CONFLICT,
        )
    return None


def _billable_items(order):
    return [item for item in order.items.all() if item.status != OrderItemStatus.VOIDED]


def _order_total(order):
    from .charges import delivery_fee

    return sum((item.price_snapshot * item.quantity for item in _billable_items(order)), Decimal("0.00")) + delivery_fee(order)


def _set_payment_status(order, value, actor, event, details=None):
    previous = order.payment_status
    order.payment_status = value
    order.save(update_fields=["payment_status", "updated_at"])
    record_order_event(order, actor, event, details=details or {"from": previous, "to": value})


def _dispatch_confirmed_order(order, actor, *, move_order_to_sent=True):
    """Fire only pending items after waiter confirmation; unconfirmed items stay off KDS.
    Returns (error response or None, the lines fired)."""
    pending_items = list(
        order.items.select_for_update().filter(status=OrderItemStatus.PENDING).select_related("product")
    )
    if not pending_items:
        return Response({"error": "error.noPendingItems"}, status=status.HTTP_400_BAD_REQUEST), []
    deduct_stock_for_order_items(pending_items)
    fire_items(pending_items)
    details = {"item_count": len(pending_items)}
    if move_order_to_sent:
        conflict = _transition_or_conflict(order, OrderStatus.SENT, actor, "sent_to_kitchen", details=details)
        if conflict:
            return conflict, pending_items
    else:
        record_order_event(order, actor, "additional_items_sent_to_kitchen", details=details)
    return None, pending_items


def _order_event_payload(order, actor_id=None, staff_id=None, **extra):
    return {
        "id": order.pk,
        "order_id": order.pk,
        "order_number": order.order_number,
        "order_code": order.order_number,
        "table_id": order.table_id,
        "table_label": order.table.label_en if order.table_id else None,
        "status": order.status,
        "actor_id": actor_id,
        "staff_id": staff_id,
        **extra,
    }


def _notify_role_staff(order, event_name, roles, actor_id=None, **extra):
    event_id = uuid.uuid4().hex
    recipients = Staff.objects.filter(branch_id=order.branch_id, role__in=roles, is_active=True)
    if actor_id is not None:
        recipients = recipients.exclude(pk=actor_id)
    recipients = recipients.values_list("pk", flat=True)
    for staff_id in recipients:
        publish_staff_event(staff_id, event_name, _order_event_payload(order, actor_id, staff_id, event_id=event_id, **extra))


_KITCHEN_LINE_STATUSES = (OrderItemStatus.FIRED, OrderItemStatus.PREPARING, OrderItemStatus.READY)
# What is still at the pass: cooking, or ready and not yet handed to the waiter.
_EXPO_LINE_Q = (
    Q(status__in=(OrderItemStatus.FIRED, OrderItemStatus.PREPARING))
    | Q(status=OrderItemStatus.READY, handed_over_at__isnull=True)
)


def _notify_kitchen(order, event_name, actor_id=None, lines=None, **extra):
    """
    Tell the kitchen about `lines` (default: the order's lines still in the
    kitchen) — only the chefs of those lines' stations, or every kitchen chef
    when a line is General or its station has nobody (kitchen/routing.py).
    Each event carries the station ids involved; None stands for General.
    """
    if lines is None:
        lines = [item for item in order.items.all() if item.status in _KITCHEN_LINE_STATUSES]
    station_ids = sorted({line.station_id for line in lines}, key=lambda value: (value is None, value or 0))
    event_id = uuid.uuid4().hex
    for staff_id in kitchen_recipient_ids(order.branch_id, lines) - {actor_id}:
        publish_staff_event(staff_id, event_name, _order_event_payload(
            order, actor_id, staff_id, event_id=event_id, station_ids=station_ids, **extra,
        ))


def _notify_order_staff(order, event_name, actor_id=None, staff_ids=None, **extra):
    recipient_ids = staff_ids if staff_ids is not None else {order.assigned_waiter_id, order.assigned_cashier_id}
    event_id = uuid.uuid4().hex
    for staff_id in recipient_ids - {None}:
        publish_staff_event(staff_id, event_name, _order_event_payload(order, actor_id, staff_id, event_id=event_id, **extra))


def _item_notice(item, quantity=None):
    """`quantity`: how many were just added, when that differs from the line's total (a merged tap)."""
    name = item.name_en_snapshot
    if item.variant_name_en_snapshot:
        name = f"{name} ({item.variant_name_en_snapshot})"
    return {"id": item.pk, "name": name, "quantity": item.quantity if quantity is None else quantity}


def _additional_batch_ready_items(order):
    batch_ids = additional_batch_item_ids(order)
    return list(order.items.filter(pk__in=batch_ids, status=OrderItemStatus.READY)) if batch_ids else []


def _sync_order_kitchen_status(order, actor):
    recompute_order_status_from_items(order, actor, event="kitchen_status_changed")


def filtered_orders(request, qs=None):
    """
    The orders the list's query parameters select — shared by the list and
    by OrderSummaryView, so the counts above the Orders screen always describe
    exactly the orders its pages contain.
    """
    qs = (qs if qs is not None else Order.objects.all()).filter(branch=request.user.branch)
    if request.user.role == StaffRole.WAITER:
        qs = qs.filter(assigned_waiter=request.user)
    params = request.query_params

    status_param = params.get("status")
    if status_param:
        qs = qs.filter(status=status_param)

    table_param = params.get("table")
    if table_param:
        qs = qs.filter(table_id=table_param)

    customer_param = params.get("customer")
    if customer_param:
        qs = qs.filter(customer_id=customer_param)

    waiter_param = params.get("waiter")
    if waiter_param:
        qs = qs.filter(assigned_waiter__isnull=True) if waiter_param.lower() == "unassigned" else qs.filter(assigned_waiter_id=waiter_param)
    cashier_param = params.get("cashier")
    if cashier_param:
        qs = qs.filter(assigned_cashier_id=cashier_param)
    search = params.get("search", "").strip()
    if search:
        # Short order number in any staff-typed form: ORD-00000020,
        # ord-20, 00000020, #20 or 20.
        order_id = resolve_order_code(search)
        qs = qs.filter(pk=order_id) if order_id else qs.none()

    if params.get("latest_per_table", "").lower() in ("1", "true", "yes"):
        # Each table's most recent order only — what the POS table map needs
        # to show, instead of every order the restaurant ever took.
        latest = qs.filter(table=OuterRef("table")).order_by("-opened_at", "-pk").values("pk")[:1]
        qs = qs.filter(table__isnull=False, pk=Subquery(latest))

    return _filter_opened_between(qs, request)


# Statuses the Orders screen counts as "pending": accepted but not yet cooking.
PENDING_STATUSES = (OrderStatus.PENDING_CASHIER, OrderStatus.AWAITING_WAITER, OrderStatus.CONFIRMED, OrderStatus.SENT)


class OrderSummaryView(APIView):
    """
    GET /api/orders/summary/ — with the same filters as GET /api/orders/,
    the counts and takings for the whole selection. The list is paged, so
    the screen cannot count them from the page it has.
    """

    permission_classes = [IsOrderStaff]

    def get(self, request):
        orders = filtered_orders(request)
        counts = orders.aggregate(
            total=Count("pk"),
            pending=Count("pk", filter=Q(status__in=PENDING_STATUSES)),
            preparing=Count("pk", filter=Q(status=OrderStatus.PREPARING)),
            ready=Count("pk", filter=Q(status=OrderStatus.READY)),
            served=Count("pk", filter=Q(status=OrderStatus.SERVED)),
            paid=Count("pk", filter=Q(payment_status=PaymentStatus.PAID)),
            cancelled=Count("pk", filter=Q(status=OrderStatus.CANCELLED)),
        )
        # Summed on its own: in the aggregate above the join to payments would
        # count an order once per payment.
        sales = Payment.objects.filter(order__in=orders.values("pk")).aggregate(total=Sum("amount"))["total"]
        # Two decimals whatever the database returns (SQLite drops them).
        return Response({**counts, "sales": str((sales or Decimal("0")).quantize(Decimal("0.01")))})


class OrderListCreateView(ListMetadataMixin, ListModelMixin, GenericAPIView):
    """
    GET lists orders for the requester's branch, filterable by ?status=,
    ?table=, and ?from=/?to= (date range on opened_at, YYYY-MM-DD) — added
    ahead of Phase 11 since reports will read from the same Order data, and
    this was the one order-related list endpoint that was simply missing.

    POST is a bespoke get-or-create (mirrors the frontend's
    getOrCreateOpenOrder: one open, non-closed/cancelled order per table),
    not a plain create — that's why this doesn't just use CreateModelMixin.
    """

    serializer_class = OrderSerializer
    permission_classes = [IsPOSStaff]

    def get_permissions(self):
        # Waiters can open an assigned table to add a round; the table and
        # assignment are checked again in post().
        if self.request.method == "GET":
            return [IsOrderStaff()]
        if getattr(self.request.user, "role", None) == StaffRole.WAITER:
            return [IsWaiterStaff()]
        return super().get_permissions()

    def get_queryset(self):
        from django.db.models import OuterRef, Subquery, Sum, DecimalField
        from django.db.models.functions import Coalesce
        from common.filters import ordering_filter
        payments = Payment.objects.filter(order_id=OuterRef("pk")).values("order_id").annotate(total=Sum("amount")).values("total")
        qs = filtered_orders(self.request, _order_queryset()).annotate(history_date=Coalesce("closed_at", "opened_at"), collected=Coalesce(Subquery(payments, output_field=DecimalField()), Decimal("0")))
        return ordering_filter(qs, self.request.query_params,
            {"order": "pk", "date": "history_date", "status": "status", "total": "collected", "source": "source"}, ["-opened_at"])

    def list_metadata(self, qs):
        from django.db.models import Sum
        paid = qs.filter(payment_status=PaymentStatus.PAID)
        amount = Payment.objects.filter(order__in=paid.values("pk")).aggregate(total=Sum("amount"))["total"]
        return {"paid_count": paid.count(), "total_spend": amount or 0}

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def post(self, request):
        table_id = request.data.get("table")
        if request.user.role == StaffRole.WAITER:
            if not table_id or not Order.objects.filter(
                table_id=table_id, branch=request.user.branch,
                assigned_waiter=request.user,
            ).exclude(status__in=(OrderStatus.CLOSED, OrderStatus.CANCELLED)).exists():
                return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)
        

        # select_for_update() on the table row makes this atomic against a
        # double-submit (two rapid clicks, or two devices opening the same
        # table at once) — without it, two near-simultaneous requests could
        # both pass the "no open order yet" check before either commits,
        # creating two open orders for the same table.
        with transaction.atomic():
            if table_id:
                table = get_object_or_404(Table.objects.select_for_update(), pk=table_id, branch=request.user.branch)
                try:
                    order, created = get_or_create_open_order(table, staff=request.user)
                except BillLocked:
                    # The customer has already asked to pay. A cashier must
                    # reopen the bill before anything else goes on it.
                    return _bill_locked_response()
            else:
                order = Order.objects.create(branch=request.user.branch, staff=request.user, source=OrderSource.POS)
                created = True
            if created:
                if request.user.role == StaffRole.WAITER:
                    order.assigned_waiter = request.user
                    order.save(update_fields=["assigned_waiter", "updated_at"])
                record_order_event(order, request.user, "order_created", details={"source": order.source})

        order = _order_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class OrderDetailView(RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [IsOrderStaff]

    def get_queryset(self):
        qs = _order_queryset().filter(branch=self.request.user.branch)
        if self.request.user.role == StaffRole.WAITER:
            qs = qs.filter(assigned_waiter=self.request.user)
        return qs


class OrderHistoryView(ListAPIView):
    serializer_class = OrderHistorySerializer
    permission_classes = [IsOrderStaff]

    def get_queryset(self):
        order_qs = Order.objects.filter(pk=self.kwargs["pk"], branch=self.request.user.branch)
        if self.request.user.role == StaffRole.WAITER:
            order_qs = order_qs.filter(assigned_waiter=self.request.user)
        get_object_or_404(order_qs)
        return OrderHistory.objects.filter(order_id=self.kwargs["pk"], order__branch=self.request.user.branch).select_related("actor", "order")


class CashierReviewView(APIView):
    permission_classes = [IsCashierStaff]

    def post(self, request, pk):
        try:
            with transaction.atomic():
                order = get_object_or_404(
                    Order.objects.select_for_update()
                    .filter(branch=request.user.branch)
                    .prefetch_related("items"),
                    pk=pk,
                )
                if order.status in (OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED):
                    pending_items = list(order.items.filter(status=OrderItemStatus.PENDING).select_related("product"))
                    if not pending_items:
                        return Response({"error": "error.orderNotAwaitingCashier"}, status=status.HTTP_409_CONFLICT)
                    deduct_stock_for_order_items(pending_items)
                    fire_items(pending_items)
                    item_details = [_item_notice(item) for item in pending_items]
                    record_order_event(order, request.user, "customer_items_reviewed_and_sent", details={
                        "item_ids": [item.pk for item in pending_items],
                        "items": item_details,
                        "actor_role": request.user.role,
                    })
                    order._prefetched_objects_cache.pop("items", None)
                    recompute_order_status_from_items(order, request.user, event="additional_items_started")
                    _notify_kitchen(order, "order:kitchen_new", request.user.pk, pending_items, items=item_details)
                    _notify_order_staff(order, "order:new_items", request.user.pk,
                                        {order.assigned_waiter_id} - {None}, items=item_details)
                else:
                    if order.status != OrderStatus.PENDING_CASHIER:
                        return Response({"error": "error.orderNotAwaitingCashier"}, status=status.HTTP_409_CONFLICT)
                    if not order.items.exclude(status=OrderItemStatus.VOIDED).exists():
                        return Response({"error": "error.orderHasNoItems"}, status=status.HTTP_409_CONFLICT)
                    # Optional `waiter`: review and assign in one step, so the
                    # cashier is not asked to "review" and then "assign".
                    extra = {"assigned_cashier": request.user}
                    waiter = None
                    waiter_id = request.data.get("waiter")
                    if waiter_id:
                        waiter = get_object_or_404(Staff, pk=waiter_id, branch=request.user.branch,
                                                   role=StaffRole.WAITER, is_active=True)
                        extra["assigned_waiter"] = waiter
                    conflict = _transition_or_conflict(order, OrderStatus.AWAITING_WAITER, request.user,
                        "cashier_reviewed", extra_fields=extra,
                        details={"waiter": waiter.pk} if waiter else None)
                    if conflict:
                        return conflict
                    if waiter:
                        _notify_order_staff(order, "order:assigned", request.user.pk, {waiter.pk})
        except ProductStockUnavailable:
            return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)
        return Response(OrderSerializer(_order_queryset().get(pk=order.pk)).data)


class AssignWaiterView(APIView):
    permission_classes = [IsCashierStaff]

    def post(self, request, pk):
        waiter_id = request.data.get("waiter")
        if not waiter_id:
            return Response({"error": "error.waiterRequired"}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            # AWAITING_WAITER is the normal assignment step (and may reassign).
            # Any other live order may only be given a waiter when it has none —
            # e.g. a null-waiter order already cooking an extra batch. Status
            # and lines are never touched here.
            if order.status in TERMINAL_ORDER_STATUSES:
                return Response({"error": "error.orderAlreadyClosed"}, status=status.HTTP_409_CONFLICT)
            if order.status != OrderStatus.AWAITING_WAITER and order.assigned_waiter_id is not None:
                return Response({"error": "error.orderAlreadyAssigned"}, status=status.HTTP_409_CONFLICT)
            waiter = get_object_or_404(Staff, pk=waiter_id, branch=request.user.branch,
                role=StaffRole.WAITER, is_active=True)
            previous_waiter = order.assigned_waiter_id
            order.assigned_waiter = waiter
            order.save(update_fields=["assigned_waiter", "updated_at"])
            record_order_event(order, request.user, "waiter_assigned", details={"from": previous_waiter, "to": waiter.pk})
            _notify_order_staff(order, "order:assigned", request.user.pk, {waiter.pk})
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        return Response(OrderSerializer(_order_queryset().get(pk=order.pk)).data)


class WaiterConfirmView(APIView):
    permission_classes = [IsWaiterStaff]

    def post(self, request, pk):
        dispatch_error = None
        try:
            with transaction.atomic():
                order = get_object_or_404(
                    Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk
                )
                if order.status != OrderStatus.AWAITING_WAITER:
                    return Response({"error": "error.orderNotAwaitingWaiter"}, status=status.HTTP_409_CONFLICT)
                if order.assigned_waiter_id is None:
                    return Response({"error": "error.orderWaiterNotAssigned"}, status=status.HTTP_409_CONFLICT)
                is_manager = request.user.role in (StaffRole.OWNER, StaffRole.MANAGER)
                if not is_manager and order.assigned_waiter_id != request.user.pk:
                    return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)
                conflict = _transition_or_conflict(
                    order,
                    OrderStatus.CONFIRMED,
                    request.user,
                    "waiter_confirmed",
                    extra_fields={"waiter_confirmed_at": timezone.now(), "waiter_confirmed_by": request.user},
                )
                if conflict:
                    return conflict
                dispatch_error, fired = _dispatch_confirmed_order(order, request.user)
                if dispatch_error:
                    transaction.set_rollback(True)
                else:
                    _notify_kitchen(order, "order:kitchen_new", request.user.pk, fired)
                    _notify_order_staff(order, "order:confirmed", request.user.pk, {order.assigned_cashier_id} - {None})
                    _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        except ProductStockUnavailable:
            return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)
        if dispatch_error:
            return dispatch_error
        return Response(OrderSerializer(_order_queryset().get(pk=order.pk)).data)


_BEFORE_KITCHEN = {OrderStatus.OPEN, OrderStatus.PENDING_CASHIER, OrderStatus.AWAITING_WAITER, OrderStatus.CONFIRMED}
# Lines already sent to the kitchen: their stock is gone, so cancelling makes it waste.
_COOKED_ITEM_STATUSES = {OrderItemStatus.FIRED, OrderItemStatus.PREPARING, OrderItemStatus.READY, OrderItemStatus.SERVED}


class CancelOrderView(APIView):
    """
    Cashiers cancel only before anything reaches the kitchen. An owner or
    manager can cancel at any stage — cooking, served, even paid — but must
    say why once food was made or money taken, because then the cancellation
    costs something: dispatched lines' stock is moved to waste (the food was
    made), and any money already paid is recorded as owed back
    (refunded_amount). What the order was worth and the stage it was at are
    frozen on the order for the cancelled-orders report.
    """

    permission_classes = [IsCashierStaff]

    def get(self, request, pk):
        """What cancelling would do, for the confirm dialog: the same figures
        and rules the POST applies, so the dialog never works them out."""
        order = get_object_or_404(Order.objects.filter(branch=request.user.branch), pk=pk)
        is_admin = request.user.role in (StaffRole.OWNER, StaffRole.MANAGER)
        live_items = list(order.items.exclude(status=OrderItemStatus.VOIDED))
        paid = sum((payment.amount for payment in order.payments.all()), Decimal("0"))
        allowed = order.status != OrderStatus.CANCELLED and (
            is_admin or (order.status not in TERMINAL_ORDER_STATUSES and order.status in _BEFORE_KITCHEN)
        )
        return Response({
            "allowed": allowed,
            "total": sum((item.price_snapshot * item.quantity for item in live_items), Decimal("0")) + delivery_fee(order),
            # Partial refunds already gave some back; cancelling returns the rest.
            "refund": paid - (order.refunded_amount or Decimal("0")),
            "cooked_plates": sum(item.quantity for item in live_items if item.status in _COOKED_ITEM_STATUSES),
            "reason_required": is_admin and (order.status not in _BEFORE_KITCHEN or paid > 0),
        })

    def post(self, request, pk):
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk
            )
            is_admin = request.user.role in (StaffRole.OWNER, StaffRole.MANAGER)
            if order.status == OrderStatus.CANCELLED:
                return Response({"error": "error.orderAlreadyClosed"}, status=status.HTTP_409_CONFLICT)
            if not is_admin:
                if order.status in TERMINAL_ORDER_STATUSES:
                    return Response({"error": "error.orderAlreadyClosed"}, status=status.HTTP_409_CONFLICT)
                if order.status not in _BEFORE_KITCHEN:
                    return Response({"error": "error.orderAlreadyInKitchen"}, status=status.HTTP_409_CONFLICT)
            reason = str(request.data.get("reason", "")).strip()[:500]
            paid = sum((payment.amount for payment in order.payments.all()), Decimal("0"))
            if is_admin and not reason and (order.status not in _BEFORE_KITCHEN or paid > 0):
                return Response({"error": "error.cancelReasonRequired"}, status=status.HTTP_400_BAD_REQUEST)
            kitchen_lines = list(order.items.filter(status__in=_KITCHEN_LINE_STATUSES))
            live_items = list(order.items.exclude(status=OrderItemStatus.VOIDED))
            total = sum((item.price_snapshot * item.quantity for item in live_items), Decimal("0")) + delivery_fee(order)
            # Dispatched lines already took their ingredients out of stock; the
            # food exists, so that stock is waste now, not a sale.
            sale_movements = StockMovement.objects.filter(
                order_item__in=[item.pk for item in live_items], reason=StockMovementReason.SALE,
            )
            wasted = sale_movements.count()
            sale_movements.update(reason=StockMovementReason.WASTE)
            from_status = order.status
            conflict = _transition_or_conflict(
                order,
                OrderStatus.CANCELLED,
                request.user,
                "order_cancelled",
                details={
                    "reason": reason,
                    "total": str(total),
                    "refund": str(paid - (order.refunded_amount or Decimal("0"))) if paid else "",
                    "waste_movements": wasted,
                    "actor_role": request.user.role,
                },
                extra_fields={
                    "cancelled_at": timezone.now(),
                    "cancel_reason": reason,
                    "cancelled_by": request.user,
                    "cancelled_from_status": from_status,
                    "cancelled_total": total,
                    "refunded_amount": paid if paid else None,
                },
            )
            if conflict:
                return conflict
            order.items.exclude(status=OrderItemStatus.VOIDED).update(status=OrderItemStatus.VOIDED)
            if paid:
                # An invoiced sale is reversed by a credit note, after commit.
                from zatca import pos as zatca_pos
                zatca_pos.order_cancelled(order.pk, actor=request.user)
                if order.source == OrderSource.APP:
                    # An online payment goes back to the customer by itself (M0 F4).
                    # After commit: never call the gateway inside the transaction.
                    from delivery.orders import refund_after_cancel
                    order_pk = order.pk
                    transaction.on_commit(lambda: refund_after_cancel(order_pk))
            _notify_order_staff(order, "order:cancelled", request.user.pk)
            if kitchen_lines:
                _notify_kitchen(order, "order:cancelled", request.user.pk, kitchen_lines)
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        return Response(OrderSerializer(_order_queryset().get(pk=order.pk)).data)


class TableOpenOrderView(APIView):
    permission_classes = [IsPOSStaff]

    def get(self, request, pk):
        table = _get_table_or_404(pk, request.user.branch)
        order = _order_queryset().filter(table=table).exclude(status__in=_TERMINAL_STATUSES).order_by("-opened_at", "-id").first()
        if not order:
            return Response({"error": "error.notFound"}, status=status.HTTP_404_NOT_FOUND)
        return Response(OrderSerializer(order).data)


class OrderItemsView(APIView):
    permission_classes = [IsOrderStaff]

    def post(self, request, pk):
        with transaction.atomic():
            table_id = Order.objects.filter(pk=pk, branch=request.user.branch).values_list("table_id", flat=True).first()
            if table_id:
                Table.objects.select_for_update().get(pk=table_id, branch=request.user.branch)
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            if request.user.role == StaffRole.WAITER and order.assigned_waiter_id != request.user.pk:
                return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)
            # A paid order whose table is not released yet takes more items in
            # the same order: it reopens and only the new lines are owed.
            if order.status == OrderStatus.PAID and order.bill_id and order.bill.status != "closed":
                reopen_paid_order_for_items(order, request.user)
            guard = _closed_order_response(order)
            if guard:
                return guard
            # Adding a line to an existing order is as much "new food on this
            # bill" as opening a new order is. Reopen a payment request only
            # after assignment and branch checks have passed.
            if _locked_bill_for_order(order, actor=request.user):
                return _bill_locked_response()
            # Before the order reaches the kitchen the new line stays pending,
            # so the same dish tapped again just grows that line. Once the
            # order is cooking, each addition is fired as its own kitchen line.
            dispatched = order.status in (OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED)
            serializer = AddOrderItemSerializer(data=request.data, context={"order": order, "merge_pending": not dispatched})
            serializer.is_valid(raise_exception=True)
            item = serializer.save()
            added = serializer.added_quantity
            if order.table_id:
                order.table.open()
            details = {"item_id": item.pk, "item_ids": [item.pk], "product_id": item.product_id, "quantity": added,
                       "items": [_item_notice(item, added)],
                       "actor_role": request.user.role}
            if request.user.role == StaffRole.WAITER:
                if order.status == OrderStatus.OPEN:
                    queue_order_for_cashier(order, request.user, "waiter_order_created", details=details)
                elif order.status in (OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED):
                    try:
                        deduct_stock_for_order_items([item])
                    except ProductStockUnavailable:
                        transaction.set_rollback(True)
                        return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)
                    fire_items([item])
                    record_order_event(order, request.user, "waiter_item_added_and_sent", details=details)
                    recompute_order_status_from_items(order, request.user, event="additional_items_started")
                    _notify_kitchen(order, "order:kitchen_new", request.user.pk, [item], items=details["items"])
                    _notify_role_staff(order, "order:new_items", {StaffRole.CASHIER}, request.user.pk, items=details["items"])
                    _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk, items=details["items"])
                else:
                    record_order_event(order, request.user, "waiter_item_added", details=details)
                    _notify_order_staff(order, "order:changed", request.user.pk, {order.assigned_cashier_id} - {None}, change_id=item.pk)
                    _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
            elif order.status in (OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED):
                try:
                    deduct_stock_for_order_items([item])
                except ProductStockUnavailable:
                    transaction.set_rollback(True)
                    return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)
                fire_items([item])
                record_order_event(order, request.user, "cashier_item_added_and_sent", details=details)
                recompute_order_status_from_items(order, request.user, event="additional_items_added")
                _notify_kitchen(order, "order:kitchen_new", request.user.pk, [item], items=details["items"])
                _notify_order_staff(order, "order:new_items", request.user.pk, {order.assigned_waiter_id} - {None}, items=details["items"])
                _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk, items=details["items"])
            else:
                queue_order_for_cashier(order, request.user, "item_added", details=details)
        return Response(OrderItemSerializer(item).data, status=status.HTTP_201_CREATED)


class OrderItemDetailView(APIView):
    """Quantity <= 0 removes the item (soft-delete), matching the frontend's
    updateItemQuantity. Snapshot fields and status are never editable here."""

    permission_classes = [IsOrderStaff]

    def patch(self, request, pk, item_id):
        with transaction.atomic():
            # Table before order, as OrderItemsView.post locks them: removing
            # the last line may free the table (free_table_if_nothing_on_it).
            table_id = Order.objects.filter(pk=pk, branch=request.user.branch).values_list("table_id", flat=True).first()
            if table_id:
                Table.objects.select_for_update().get(pk=table_id, branch=request.user.branch)
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            return self._patch_locked(request, order, item_id)

    def _patch_locked(self, request, order, item_id):
        guard = _closed_order_response(order)
        if guard:
            return guard
        if request.user.role == StaffRole.WAITER and (
            order.assigned_waiter_id != request.user.pk or order.status != OrderStatus.AWAITING_WAITER
        ):
            return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)

        item = get_object_or_404(OrderItem.objects.select_for_update(), pk=item_id, order=order)
        if item.status != OrderItemStatus.PENDING:
            return Response({"error": "error.itemAlreadyInKitchen"}, status=status.HTTP_409_CONFLICT)

        before = {"quantity": item.quantity, "notes": item.notes}

        quantity = request.data.get("quantity")
        if quantity is not None:
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                return Response({"error": "error.quantityInvalid"}, status=status.HTTP_400_BAD_REQUEST)
            if quantity <= 0:
                details = {"item_id": item.pk, "product_id": item.product_id, "items": [_item_notice(item)], **before}
                item.delete()
                emptied = not order.items.exclude(status=OrderItemStatus.VOIDED).exists()
                if request.user.role == StaffRole.WAITER:
                    record_order_event(order, request.user, "waiter_item_removed", details=details)
                    if emptied:
                        # Nothing left for the waiter to confirm: hand the order
                        # back to the cashier (this also unassigns the waiter,
                        # so it leaves their list), who cancels it or adds items.
                        queue_order_for_cashier(order, request.user, "order_emptied", details=details)
                    else:
                        _notify_order_staff(order, "order:changed", request.user.pk, {order.assigned_cashier_id} - {None}, change_id=item_id)
                        _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
                elif emptied and order.customer_id is None and order.status in (OrderStatus.OPEN, OrderStatus.PENDING_CASHIER):
                    # Staff took every line off their own ticket before it went
                    # anywhere: drop the order rather than leave an empty number.
                    # Payload first — it reads the order, which is gone after.
                    _notify_role_staff(order, "order:admin_update", {StaffRole.CASHIER, StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
                    table = order.table
                    if delete_if_draft(order):
                        if table:
                            free_table_if_nothing_on_it(table)
                        return Response(status=status.HTTP_204_NO_CONTENT)
                    record_order_event(order, request.user, "item_removed", details=details)
                    queue_order_for_cashier(order, request.user, "order_revised")
                else:
                    record_order_event(order, request.user, "item_removed", details=details)
                    queue_order_for_cashier(order, request.user, "order_revised")
                if emptied:
                    _notify_role_staff(order, "order:empty", {StaffRole.CASHIER, StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
                    if order.table_id:
                        free_table_if_nothing_on_it(order.table)
                return Response(status=status.HTTP_204_NO_CONTENT)
            available, _reason = check_product_stock(item.product, quantity)
            if not is_available_today(item.product):
                available = False
            if not available:
                return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)
            item.quantity = quantity

        notes = request.data.get("notes")
        if notes is not None:
            item.notes = notes

        item.save()
        details = {
            "item_id": item.pk,
            "product_id": item.product_id,
            "items": [_item_notice(item)],
            "before": before,
            "after": {"quantity": item.quantity, "notes": item.notes},
        }
        if request.user.role == StaffRole.WAITER:
            record_order_event(order, request.user, "waiter_item_updated", details=details)
            _notify_order_staff(order, "order:changed", request.user.pk, {order.assigned_cashier_id} - {None}, change_id=item.pk)
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        else:
            record_order_event(order, request.user, "item_updated", details=details)
            queue_order_for_cashier(order, request.user, "order_revised")
        return Response(OrderItemSerializer(item).data)


class SendToKitchenView(APIView):
    """
    Flips pending items to fired and deducts recipe stock for each. Wrapped
    in one transaction with select_for_update() on both the pending items
    (so a double-submit of this same request can't double-deduct) and, deeper
    inside adjust_stock(), on each InventoryItem row (so two different
    orders needing the same ingredient can't both read stale stock and
    oversell). See docs/backend-plan.md's Risks section — this is the one
    the plan called out by name.
    """

    permission_classes = [IsOrderStaff]

    def post(self, request, pk):
        order = _get_order_or_404(pk, request.user.branch)
        is_additional_batch = order.status in (
            OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED,
        )
        if not is_additional_batch and request.user.role not in (
            StaffRole.OWNER, StaffRole.MANAGER, StaffRole.WAITER,
        ):
            return Response({"error": "error.forbidden"}, status=status.HTTP_403_FORBIDDEN)
        if request.user.role == StaffRole.WAITER and order.assigned_waiter_id != request.user.pk:
            return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)
        if not is_additional_batch and order.status != OrderStatus.CONFIRMED:
            return Response({"error": "error.waiterConfirmationRequired"}, status=status.HTTP_409_CONFLICT)
        if is_additional_batch and request.user.role not in (StaffRole.WAITER, StaffRole.CASHIER, StaffRole.OWNER, StaffRole.MANAGER):
            return Response({"error": "error.forbidden"}, status=status.HTTP_403_FORBIDDEN)
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk, branch=request.user.branch)
                if is_additional_batch and order.status not in (
                    OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED,
                ):
                    return Response({"error": "error.orderTransitionInvalid"}, status=status.HTTP_409_CONFLICT)
                if not is_additional_batch and order.status != OrderStatus.CONFIRMED:
                    return Response({"error": "error.orderTransitionInvalid"}, status=status.HTTP_409_CONFLICT)
                dispatch_error, fired = _dispatch_confirmed_order(
                    order, request.user, move_order_to_sent=not is_additional_batch,
                )
                if dispatch_error:
                    return dispatch_error
                if is_additional_batch:
                    getattr(order, "_prefetched_objects_cache", {}).pop("items", None)
                    recompute_order_status_from_items(order, request.user, event="additional_items_started")
                    _notify_kitchen(order, "order:kitchen_new", request.user.pk, fired)
                    _notify_order_staff(order, "order:changed", request.user.pk)
        except ProductStockUnavailable:
            return Response({"error": "error.productUnavailable"}, status=status.HTTP_409_CONFLICT)

        # _get_order_or_404 prefetched order.items before the bulk .update()
        # above ran, so that cache is now stale — re-fetch fresh rather than
        # serialize `order` directly, or the response would still show the
        # items as "pending" even though the DB is correct.
        order = _get_order_or_404(pk, request.user.branch)
        return Response(OrderSerializer(order).data)


class OrderPaymentsView(APIView):
    permission_classes = [IsCashierStaff]

    def post(self, request, pk):
        idempotency_key = str(request.data.get("request_id") or request.headers.get("Idempotency-Key", "")).strip()
        if not idempotency_key or len(idempotency_key) > 128:
            return Response({"error": "error.idempotencyKeyRequired"}, status=status.HTTP_400_BAD_REQUEST)
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk
            )
            existing = Payment.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                same_request = (
                    existing.order_id == order.pk
                    and existing.amount == serializer.validated_data["amount"]
                    and existing.method == serializer.validated_data["method"]
                    and existing.tip == serializer.validated_data.get("tip")
                    and existing.cash_tendered == serializer.validated_data.get("cash_tendered")
                )
                if not same_request:
                    return Response({"error": "error.idempotencyKeyConflict"}, status=status.HTTP_409_CONFLICT)
                return Response(PaymentSerializer(existing).data, status=status.HTTP_200_OK)
            if order.status != OrderStatus.SERVED:
                return Response({"error": "error.orderNotServed"}, status=status.HTTP_409_CONFLICT)
            amount = serializer.validated_data["amount"]
            paid_before = sum(
                (payment.amount for payment in order.payments.all()), Decimal("0.00")
            )
            total = _order_total(order)
            if amount > total - paid_before:
                return Response({"error": "error.paymentExceedsBalance"}, status=status.HTTP_400_BAD_REQUEST)
            payment = Payment.objects.create(order=order, idempotency_key=idempotency_key, **serializer.validated_data)
            paid_after = paid_before + amount
            payment_status = PaymentStatus.PAID if paid_after >= total else PaymentStatus.PARTIAL
            if payment_status == PaymentStatus.PAID:
                conflict = _transition_or_conflict(
                    order,
                    OrderStatus.PAID,
                    request.user,
                    "payment_completed",
                    details={"payment_id": payment.pk, "paid_total": str(paid_after), "order_total": str(total), "tip": str(payment.tip or Decimal("0.00"))},
                    extra_fields={"payment_status": payment_status},
                )
                if conflict:
                    return conflict
                # Paid in full: this payment completes the settlement, so the
                # order gets its tax invoice — after commit, never in the way.
                from zatca import pos as zatca_pos
                zatca_pos.orders_paid([order.pk], actor=request.user)
            else:
                _set_payment_status(
                    order,
                    payment_status,
                    request.user,
                    "payment_recorded",
                    {"payment_id": payment.pk, "paid_total": str(paid_after), "order_total": str(total), "tip": str(payment.tip or Decimal("0.00"))},
                )
            _notify_order_staff(order, "order:payment", request.user.pk, {order.assigned_cashier_id} - {None}, tip=str(payment.tip or Decimal("0.00")))
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk, payment_id=payment.pk)
            if order.bill_id:
                # Money taken at the till for this order also counts on its
                # table bill; once nothing is left owing, the bill is paid.
                from .billing import settle_bill_if_covered
                settle_bill_if_covered(order.bill_id, payment.method, actor=request.user)
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)


class CloseOrderView(APIView):
    permission_classes = [IsCashierStaff]

    def post(self, request, pk):
        order = _get_order_or_404(pk, request.user.branch)
        if order.status != OrderStatus.PAID:
            return Response({"error": "error.orderMustBePaid"}, status=status.HTTP_409_CONFLICT)
        conflict = _transition_or_conflict(
            order,
            OrderStatus.CLOSED,
            request.user,
            "order_closed",
            extra_fields={"closed_at": timezone.now()},
        )
        if conflict:
            return conflict
        return Response(OrderSerializer(order).data)


class KitchenTicketsView(ListAPIView):
    """Orders with at least one item still needing kitchen attention. Order-
    level status (open/sent/closed/...) stays POS's concern — this doesn't
    touch it, only item-level status via OrderItemStatusView below.

    ?scope=history switches to the kitchen log: every order that had anything
    fired to the kitchen, newest first, with all of its fired lines whatever
    became of them. Either scope narrows by ?from= / ?to= (opened date),
    ?table=<id>, ?type=dine_in|takeaway|qr|web and ?search=<order number>.

    ?stations= picks whose lines count (kitchen/routing.station_scope): a
    kitchen chef defaults to `mine`, head chefs, owners and managers to
    `all`. Each line says its station and `is_mine`, so the other stations'
    lines of the same order can be shown greyed.

    ?scope=expo is the head chef's pass: every station's lines still in the
    kitchen (ready ones included) and `all_ready` once the order can be
    handed to its waiter (OrderHandoverView). Head chefs, owners and
    managers only; ?stations= does not apply."""

    serializer_class = KitchenTicketOrderSerializer
    permission_classes = [IsKitchenStaff]

    def get_permissions(self):
        if self._scope() == "expo":
            return [IsKitchenLead()]
        return super().get_permissions()

    def _scope(self):
        scope = self.request.query_params.get("scope")
        return scope if scope in ("history", "expo") else "live"

    def _stations(self):
        if not hasattr(self, "_station_scope"):
            raw = "all" if self._scope() == "expo" else self.request.query_params.get("stations")
            self._station_scope = station_scope(self.request.user, raw)
        return self._station_scope

    def get_serializer_context(self):
        return {
            **super().get_serializer_context(), "scope": self._scope(), "stations": self._stations(),
            "cook_station_ids": cookable_station_ids(self.request.user),
        }

    def get_queryset(self):
        qs = Order.objects.select_related("table", "assigned_waiter").prefetch_related(
            "history", "items__variant", "items__product__recipe_items__inventory_item",
            "items__station", "items__started_by", "items__station_moved_by",
        ).filter(branch=self.request.user.branch)
        # ?stations=mine|all|<ids>[,general] — only orders with a line at one
        # of these stations. The station condition sits in the same filter()
        # as the line condition so both apply to the SAME line.
        station_q = self._stations().item_q()
        if self._scope() == "history":
            line_q = Q(items__fired_at__isnull=False)
            qs = qs.filter(line_q & station_q if station_q else line_q).distinct().order_by("-opened_at")
        elif self._scope() == "expo":
            # Only orders with something still at the pass (one filter() call,
            # so both conditions hold for the same line).
            qs = qs.filter(
                Q(items__status__in=(OrderItemStatus.FIRED, OrderItemStatus.PREPARING))
                | Q(items__status=OrderItemStatus.READY, items__handed_over_at__isnull=True)
            ).distinct()
        else:
            line_q = Q(items__status__in=_KITCHEN_LINE_STATUSES)
            qs = qs.filter(line_q & station_q if station_q else line_q).distinct()

        params = self.request.query_params
        if params.get("table"):
            qs = qs.filter(table_id=params["table"])
        order_type = params.get("type")
        if order_type == "dine_in":
            qs = qs.filter(source=OrderSource.POS, table__isnull=False)
        elif order_type == "takeaway":
            qs = qs.filter(source=OrderSource.POS, table__isnull=True)
        elif order_type in (OrderSource.QR, OrderSource.WEB, OrderSource.APP):
            qs = qs.filter(source=order_type)
        elif order_type:
            return qs.none()
        search = params.get("search", "").strip()
        if search:
            order_id = resolve_order_code(search)
            qs = qs.filter(pk=order_id) if order_id else qs.none()
        return _filter_opened_between(qs, self.request)


class KitchenPrintView(APIView):
    """
    POST {"stations": "3,5,general", "since": <ISO time>} — a station's
    printer screen takes the lines it should print: fired or being made,
    at those stations (kitchen/routing.station_scope, so `all` works for a
    one-printer kitchen), fired at or after `since` (when the screen turned
    auto-print on, so switching it on never prints the whole backlog), and
    not printed yet. They are marked printed in the same transaction, so of
    two screens at one station only one gets each line.

    Returns the tickets to print — each order with only the claimed lines.
    """

    permission_classes = [IsKitchenStaff]

    def post(self, request):
        raw = (request.data.get("stations") or "").strip()
        if not raw or raw.lower() == "mine":
            return Response({"error": "error.stationRequired"}, status=status.HTTP_400_BAD_REQUEST)
        since = parse_datetime(str(request.data.get("since") or ""))
        if since is None:
            return Response({"error": "error.dateInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        if timezone.is_naive(since):
            since = timezone.make_aware(since)
        scope = station_scope(request.user, raw)
        with transaction.atomic():
            lines = OrderItem.objects.select_for_update().filter(
                order__branch=request.user.branch,
                status__in=(OrderItemStatus.FIRED, OrderItemStatus.PREPARING),
                fired_at__gte=since, printed_at__isnull=True,
            )
            item_q = scope.item_q(prefix="")
            if item_q is not None:
                lines = lines.filter(item_q)
            claimed = {item.pk: item.order_id for item in lines}
            if claimed:
                OrderItem.objects.filter(pk__in=claimed).update(printed_at=timezone.now())
        orders = Order.objects.filter(pk__in=set(claimed.values())).select_related(
            "table", "assigned_waiter",
        ).prefetch_related(
            "items__variant", "items__product__recipe_items__inventory_item", "items__station", "items__started_by",
        ).order_by("opened_at", "pk")
        context = {
            "request": request, "stations": scope, "only_item_ids": set(claimed),
            "cook_station_ids": cookable_station_ids(request.user),
        }
        return Response({"results": KitchenTicketOrderSerializer(orders, many=True, context=context).data})


_KDS_ITEM_TRANSITIONS = {
    OrderItemStatus.FIRED: {OrderItemStatus.PREPARING, OrderItemStatus.VOIDED},
    OrderItemStatus.PREPARING: {OrderItemStatus.READY, OrderItemStatus.VOIDED},
    OrderItemStatus.READY: {OrderItemStatus.SERVED, OrderItemStatus.VOIDED},
}


class OrderItemStatusView(APIView):
    """Kitchen progresses an already-fired item forward (preparing/ready/
    served) or voids it. Can't touch an item that's still pending (never
    fired) or already at a terminal status (served/voided)."""

    permission_classes = [IsKitchenStaff]

    def get_permissions(self):
        # Waiters may mark only their assigned, ready items served; kitchen
        # staff retain the fired -> preparing -> ready workflow.
        if getattr(self.request.user, "role", None) == StaffRole.WAITER:
            return [IsWaiterStaff()]
        return [IsKitchenStaff()]

    def patch(self, request, pk, item_id):
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            item = get_object_or_404(OrderItem.objects.select_for_update(), pk=item_id, order=order)
            return self._patch_locked(request, order, item)

    def _patch_locked(self, request, order, item):

        new_status = request.data.get("status")
        if new_status not in {value for values in _KDS_ITEM_TRANSITIONS.values() for value in values}:
            return Response({"error": "error.statusInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        if request.user.role == StaffRole.WAITER:
            if new_status != OrderItemStatus.SERVED or order.assigned_waiter_id != request.user.pk:
                return Response({"error": "error.orderNotAssignedToWaiter"}, status=status.HTTP_403_FORBIDDEN)
        elif (request.user.role == StaffRole.KITCHEN and new_status == OrderItemStatus.SERVED
              and not can_run_kitchen(request.user)):
            return Response({"error": "error.statusInvalid"}, status=status.HTTP_403_FORBIDDEN)
        if order.status in TERMINAL_ORDER_STATUSES:
            return Response({"error": "error.orderClosed"}, status=status.HTTP_409_CONFLICT)
        if item.status == OrderItemStatus.PENDING:
            return Response({"error": "error.itemNotFired"}, status=status.HTTP_409_CONFLICT)
        # Serving is per line: a READY line can be served while other lines of
        # the same order are still cooking; the parent is recomputed below.
        if new_status == OrderItemStatus.SERVED and item.status != OrderItemStatus.READY:
            return Response({"error": "error.itemNotReady"}, status=status.HTTP_409_CONFLICT)
        # A line started by one chef is theirs: anyone else — a second Start
        # included — is told who has it, so nobody makes it twice. A kitchen
        # lead may still finish it (kitchen/routing.can_cook).
        if request.user.role != StaffRole.WAITER:
            cook_stations = cookable_station_ids(request.user)
            taken = item.started_by_id is not None and item.started_by_id != request.user.pk
            if taken and (cook_stations is not None or new_status == OrderItemStatus.PREPARING):
                return Response({
                    "error": "error.itemAlreadyStarted",
                    "started_by": item.started_by_id,
                    "started_by_name": item.started_by.name,
                }, status=status.HTTP_409_CONFLICT)
            # Another station's line stays that station's, even on the All view.
            if not can_cook(request.user, item, cook_stations):
                return Response({"error": "error.notYourStation"}, status=status.HTTP_403_FORBIDDEN)
        if item.status not in _KDS_ITEM_TRANSITIONS or new_status not in _KDS_ITEM_TRANSITIONS[item.status]:
            return Response({"error": "error.itemAlreadyFinal"}, status=status.HTTP_409_CONFLICT)

        previous_order_status = order.status
        previous_item_status = item.status
        reclassified_waste = 0
        if new_status == OrderItemStatus.VOIDED:
            sale_movements = StockMovement.objects.filter(order_item=item, reason=StockMovementReason.SALE)
            reclassified_waste = sale_movements.count()
            sale_movements.update(reason=StockMovementReason.WASTE)
            # A void always happens after dispatch here (pending lines are
            # removed, not voided), so the stock is already gone: say so in
            # plain words on the order's history.
            record_order_event(order, request.user, "item_voided_after_dispatch", details={
                "item_id": item.pk,
                "items": [_item_notice(item)],
                "from": previous_item_status,
                "waste_movements": reclassified_waste,
                "message": "Line voided after dispatch, stock moved to waste",
                "actor_role": request.user.role,
            })
        item.status = new_status
        update_fields = ["status", "updated_at"]
        if new_status == OrderItemStatus.PREPARING and item.started_by_id is None:
            item.started_by = request.user
            item.started_at = timezone.now()
            update_fields += ["started_by", "started_at"]
        if new_status == OrderItemStatus.READY and item.ready_at is None:
            item.ready_at = timezone.now()
            update_fields.append("ready_at")
        item.save(update_fields=update_fields)
        record_order_event(
            order,
            request.user,
            "kitchen_item_status_changed",
            details={"item_id": item.pk, "items": [_item_notice(item)], "from": previous_item_status, "to": new_status,
                     **({"reclassified_sale_movements_as_waste": reclassified_waste} if new_status == OrderItemStatus.VOIDED else {})},
        )
        getattr(order, "_prefetched_objects_cache", {}).pop("items", None)
        _sync_order_kitchen_status(order, request.user)
        _notify_kitchen(order, "order:changed", request.user.pk, change_id=item.pk, item_status=new_status)
        if (new_status == OrderItemStatus.PREPARING and previous_order_status != OrderStatus.PREPARING
                and order.status == OrderStatus.PREPARING):
            _notify_order_staff(order, "order:preparing", request.user.pk)
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        elif new_status == OrderItemStatus.READY and previous_order_status != OrderStatus.READY and order.status == OrderStatus.READY:
            ready_items = _additional_batch_ready_items(order)
            _notify_order_staff(order, "order:ready", request.user.pk, {order.assigned_waiter_id} - {None},
                                items=[_item_notice(ready) for ready in ready_items])
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        return Response(OrderItemSerializer(item).data)


_MOVABLE_ITEM_STATUSES = (OrderItemStatus.PENDING, OrderItemStatus.FIRED)


class OrderItemStationView(APIView):
    """
    POST {"station": <id> | null} — send one line to another kitchen station
    (null = General), e.g. the BBQ chef is off today. The cashier does it
    while reviewing; a head chef, owner or manager also once it is in the
    kitchen. Only until a chef has started it: a line being cooked stays
    where it is. A pending line keeps the chosen station when it is fired.
    """

    permission_classes = [IsStationRouter]

    def post(self, request, pk, item_id):
        if "station" not in request.data:
            return Response({"error": "error.stationRequired"}, status=status.HTTP_400_BAD_REQUEST)
        station = None
        station_id = request.data.get("station")
        if station_id not in (None, ""):
            if str(station_id).isdigit():
                station = KitchenStation.objects.filter(
                    pk=station_id, branch=request.user.branch, is_active=True,
                ).first()
            if station is None:
                return Response({"error": "error.stationNotFound"}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            item = get_object_or_404(OrderItem.objects.select_for_update(), pk=item_id, order=order)
            if order.status in TERMINAL_ORDER_STATUSES:
                return Response({"error": "error.orderClosed"}, status=status.HTTP_409_CONFLICT)
            if item.status not in _MOVABLE_ITEM_STATUSES:
                return Response({"error": "error.itemAlreadyStarted"}, status=status.HTTP_409_CONFLICT)
            # Once in the kitchen, which chef cooks it is the kitchen lead's call.
            if item.status == OrderItemStatus.FIRED and not can_run_kitchen(request.user):
                return Response({"error": "error.forbidden"}, status=status.HTTP_403_FORBIDDEN)
            previous_name = item.station.name_en if item.station_id else None
            previous = move_line(item, station, request.user)
            notice = _item_notice(item)
            record_order_event(order, request.user, "item_station_moved", details={
                "item_id": item.pk,
                "items": [notice],
                "from": previous,
                "to": item.station_id,
                # None is General.
                "from_name": previous_name,
                "to_name": station.name_en if station else None,
                "actor_role": request.user.role,
            })
            if item.status == OrderItemStatus.FIRED and previous != item.station_id:
                # The old station drops it, the new one gets it as new work.
                _notify_kitchen(order, "order:changed", request.user.pk, [SimpleNamespace(station_id=previous)],
                                change_id=item.pk)
                _notify_kitchen(order, "order:kitchen_new", request.user.pk, [item], items=[notice])
        return Response(OrderItemSerializer(item).data)


class OrderHandoverView(APIView):
    """
    The pass: once every line the kitchen has for an order is ready, the
    head chef hands it to the waiter. The lines stay READY — serving is still
    the waiter's step at the table (OrderItemStatusView) — they are stamped
    handed_over_at, leave the expo screen, and the waiter is told to pick
    them up. Refused while any station is still cooking.
    """

    permission_classes = [IsKitchenLead]

    def post(self, request, pk):
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().filter(branch=request.user.branch), pk=pk)
            if order.status in TERMINAL_ORDER_STATUSES:
                return Response({"error": "error.orderClosed"}, status=status.HTTP_409_CONFLICT)
            lines = list(order.items.select_for_update().filter(_EXPO_LINE_Q))
            ready = [item for item in lines if item.status == OrderItemStatus.READY]
            if not ready or len(ready) != len(lines):
                return Response({"error": "error.orderNotReady"}, status=status.HTTP_409_CONFLICT)
            now = timezone.now()
            for item in ready:
                item.handed_over_at = now
                item.save(update_fields=["handed_over_at", "updated_at"])
            notices = [_item_notice(item) for item in ready]
            record_order_event(order, request.user, "kitchen_handover", details={
                "item_ids": [item.pk for item in ready],
                "items": notices,
                "actor_role": request.user.role,
            })
            _notify_kitchen(order, "order:changed", request.user.pk, ready)
            _notify_order_staff(order, "order:handed_over", request.user.pk, items=notices)
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, request.user.pk)
        return Response(OrderSerializer(_order_queryset().get(pk=order.pk)).data)


class OrderCustomerView(APIView):
    """
    Links (or clears, with `{"customer": null}`) the guest on an order — the
    POS payment screen's optional "add a phone number" step.

    It needs its own endpoint because OrderSerializer is entirely read-only and
    POST /api/orders/ is a get-or-create keyed on the table, so there is no
    other way to put a customer onto an order that already exists. Phase 13's
    public QR flow is what will normally set this at creation time.
    """

    permission_classes = [IsPOSStaff]

    @transaction.atomic
    def post(self, request, pk):
        order = _get_order_or_404(pk, request.user.branch)
        if order.table_id:
            Table.objects.select_for_update().get(pk=order.table_id)
        order = Order.objects.select_for_update().get(pk=order.pk)
        guard = _closed_order_response(order)
        if guard:
            return guard
        customer_id = request.data.get("customer")
        customer = None if customer_id in (None, "") else get_object_or_404(
            Customer, pk=customer_id, branch=request.user.branch)
        if order.table_id and order.bill_id:
            from .models import Bill, BillStatus
            bill = Bill.objects.select_for_update().get(pk=order.bill_id)
            # Linking a POS visit is allowed; moving an active customer's
            # financial record to another person is not.
            if bill.status == BillStatus.CLOSED or (bill.customer_id and bill.customer_id != getattr(customer, "pk", None)):
                return Response({"error": "error.tableOccupied"}, status=status.HTTP_409_CONFLICT)
            if customer and not bill.customer_id:
                if Bill.objects.filter(table_id=order.table_id).exclude(status=BillStatus.CLOSED).exclude(pk=bill.pk).exists():
                    return Response({"error": "error.tableOccupied"}, status=status.HTTP_409_CONFLICT)
                bill.customer = customer
                bill.save(update_fields=["customer", "updated_at"])
                bill.orders.update(customer=customer)
        order.customer = customer
        order.save(update_fields=["customer", "updated_at"])
        if customer:
            customer.last_order_at = timezone.now()
            customer.save(update_fields=["last_order_at", "updated_at"])
        return Response(OrderSerializer(order).data)


def _submission_session_finished(submission):
    """True when a stored customer submission belongs to a finished seating."""
    from .models import BillStatus

    order = submission.order
    if order.status in (OrderStatus.CLOSED, OrderStatus.CANCELLED):
        return True
    return bool(order.bill_id and order.bill.status == BillStatus.CLOSED)


class PublicOrderCreateView(APIView):
    """
    Public (AllowAny) — a customer's phone submitting its cart, scoped either
    to a scanned table token or to the public website's default/selected branch.
    One call does what OrderListCreateView.post +
    OrderItemsView.post + OrderCustomerView.post separately do for staff,
    since "submit my order" is a single customer action, not three requests.
    Also doubles as "add more items to an already-open QR order" — calling
    this again for the same table just appends to the existing order rather
    than erroring, since a customer might order a starter, then dessert later.
    """

    permission_classes = [AllowAny]
    require_table = False

    def post(self, request):
        # Accepts the raw "/t/<token>" QR payload as well as a bare token,
        # via the same helper TableBySessionView uses — the phone can post
        # exactly what it scanned or had typed in, unnormalised.
        raw_token = request.data.get("session_token")
        token = parse_qr_payload(raw_token)
        from customers.services import normalize_phone
        submitted_phone = str(request.data.get("phone", "")).strip()
        phone = normalize_phone(submitted_phone)
        items_data = request.data.get("items")
        if raw_token and not token:
            return Response({"error": "error.invalidSessionToken"}, status=status.HTTP_400_BAD_REQUEST)
        if self.require_table and not token:
            return Response({"error": "error.sessionTokenRequired"}, status=status.HTTP_400_BAD_REQUEST)
        branch = None
        table = None
        if token:
            table = Table.objects.filter(session_token=token).first()
            if table is None:
                return Response({"error": "error.invalidSessionToken"}, status=status.HTTP_404_NOT_FOUND)
            branch = table.branch
        else:
            from branches.models import Branch
            branch_id = request.data.get("branch_id")
            branch = get_object_or_404(Branch, pk=branch_id) if branch_id else Branch.objects.order_by("id").first()
            if branch is None:
                return Response({"error": "error.noBranch"}, status=status.HTTP_404_NOT_FOUND)
        if not phone:
            return Response({"error": "error.phoneRequired"}, status=status.HTTP_400_BAD_REQUEST)
        if not items_data:
            return Response({"error": "error.itemsRequired"}, status=status.HTTP_400_BAD_REQUEST)
        idempotency_key = str(request.data.get("request_id") or request.headers.get("Idempotency-Key", "")).strip()
        if not idempotency_key or len(idempotency_key) > 128:
            return Response({"error": "error.idempotencyKeyRequired"}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            if table:
                table = Table.objects.select_for_update().get(pk=table.pk)
            if table:
                location_payload = request.data.copy()
                validate_branch_location(table.branch, location_payload)
            request_hash = hashlib.sha256(json.dumps({
                "branch": branch.pk,
                "table": table.pk if table else None,
                "phone": phone,
                "name": str(request.data.get("name", "")),
                "items": items_data,
            }, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
            previous = CustomerOrderSubmission.objects.select_for_update().filter(idempotency_key=idempotency_key).first()
            if previous and _submission_session_finished(previous):
                # The key was last used for an order that is closed/cancelled
                # or whose bill was released — a new seating reusing a stale
                # key must get a new order, not the old one back. The record
                # is re-pointed below instead of inserted.
                stale_submission, previous = previous, None
            else:
                stale_submission = None
            if previous:
                legacy_hash = hashlib.sha256(json.dumps({
                    "branch": branch.pk,
                    "table": table.pk if table else None,
                    "phone": submitted_phone,
                    "name": str(request.data.get("name", "")),
                    "items": items_data,
                }, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
                if previous.request_hash not in (request_hash, legacy_hash):
                    return Response({"error": "error.idempotencyKeyConflict"}, status=status.HTTP_409_CONFLICT)
                order = previous.order
                return Response(PublicOrderSerializer(order).data, status=status.HTTP_200_OK)

            if table:
                from .billing import table_customer_access
                _, _, can_order = table_customer_access(table, phone)
                if not can_order:
                    return Response({"error": "error.tableOccupied"}, status=status.HTTP_409_CONFLICT)

            customer, _ = find_or_create_customer(branch, submitted_phone, request.data.get("name", ""))
            try:
                if table:
                    # Keep one order per active table session so later rounds
                    # remain visible on the same waiter ticket and customer tracker.
                    order, created = get_or_create_open_order(
                        table, customer=customer, source=OrderSource.QR, reopen_requested=True,
                    )
                else:
                    order = Order.objects.create(branch=branch, customer=customer, source=OrderSource.WEB)
                    created = True
            except BillLocked:
                # This table has already asked for the bill. Blocking here is
                # the whole point of pay_requested: the amount the customer is
                # about to pay must not be able to change under them.
                # Checked BEFORE table.open() below, which would otherwise
                # flip the table back from `needs-bill` to `occupied` on a
                # request we are about to refuse (a `return` inside
                # transaction.atomic() commits — it does not roll back).
                return _bill_locked_response()
            if table:
                table.open()  # Preserve the permanent QR and mark occupied only when an order is placed.
            if created:
                record_order_event(order, None, "order_created", details={"source": order.source})
            if order.customer_id is None:
                order.customer = customer
                order.save(update_fields=["customer", "updated_at"])

            # Customer lines always wait for the cashier (pending), so the same
            # dish again — in this cart or a later round — grows that line.
            added_items = {}
            for line in items_data:
                item_serializer = AddOrderItemSerializer(data=line, context={"order": order, "merge_pending": True})
                item_serializer.is_valid(raise_exception=True)
                item = item_serializer.save()
                previous = added_items.get(item.pk, (item, 0))[1]
                added_items[item.pk] = (item, previous + item_serializer.added_quantity)

            details = {
                "item_ids": list(added_items),
                "items": [_item_notice(item, quantity) for item, quantity in added_items.values()],
                "actor_role": "customer",
            }
            dispatched_order = order.status in (OrderStatus.SENT, OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.SERVED)
            if dispatched_order:
                # Keep parent state and assignment intact while the cashier
                # reviews the new pending batch.
                record_order_event(order, None, "customer_items_added", details=details)
            else:
                queue_order_for_cashier(order, None, "customer_order_placed", details=details)
            if stale_submission is not None:
                stale_submission.order = order
                stale_submission.request_hash = request_hash
                stale_submission.save(update_fields=["order", "request_hash", "updated_at"])
            else:
                CustomerOrderSubmission.objects.create(
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    order=order,
                )
            _notify_role_staff(order, "order:cashier_review", {StaffRole.CASHIER}, None, items=details["items"])
            _notify_role_staff(order, "order:admin_update", {StaffRole.OWNER, StaffRole.MANAGER}, None)

            customer.last_order_at = timezone.now()
            customer.save(update_fields=["last_order_at", "updated_at"])

        order = Order.objects.prefetch_related("items").get(pk=order.pk)
        return Response(PublicOrderSerializer(order).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class PublicOrderTrackView(APIView):
    """
    Optional fallback lookup for another device: order number (or the hidden
    tracking token) plus the customer's phone. The normal customer page reads
    the table session instead and never needs this.

    Only FAILED lookups are rate-limited (per IP, the public-order-track rate):
    successful lookups are never counted, so a dining room sharing one wifi IP
    is not locked out by its own polling.
    """
    permission_classes = [AllowAny]
    failed_lookups = FailedLookupLimiter("public-order-track")

    def get(self, request):
        from customers.services import phones_match

        if self.failed_lookups.is_blocked(request):
            return Response({"error": "error.tooManyRequests"}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        code = str(request.query_params.get("order_code", "")).strip()
        phone = str(request.query_params.get("phone", "")).strip()
        order_id = resolve_order_code(code)
        order = None
        if order_id:
            order = Order.objects.filter(pk=order_id).select_related("customer", "bill").prefetch_related("items", "history").first()
        if order and (not order.customer_id or not phones_match(order.customer.phone, phone)):
            order = None
        if not order:
            self.failed_lookups.record_failure(request)
            return Response({"error": "error.orderNotFound"}, status=status.HTTP_404_NOT_FOUND)
        return Response(PublicOrderSerializer(order).data)


class PublicOrderBySessionView(APIView):
    """Resolve one exact table order with the order code and customer's phone."""
    permission_classes = [AllowAny]

    def get(self, request, token, order_id):
        token = parse_qr_payload(token)
        from customers.services import phones_match
        phone = str(request.query_params.get("phone", "")).strip()
        if not token or not phone:
            return Response({"error": "error.orderNotFound"}, status=status.HTTP_404_NOT_FOUND)
        table = Table.objects.filter(session_token=token).first()
        if table is None:
            return Response({"error": "error.orderNotFound"}, status=status.HTTP_404_NOT_FOUND)
        order = Order.objects.filter(pk=order_id, table=table).select_related("customer", "bill").prefetch_related("items", "history").first()
        if order and (not order.customer_id or not phones_match(order.customer.phone, phone)):
            order = None
        if order is None:
            return Response({"error": "error.orderNotFound"}, status=status.HTTP_404_NOT_FOUND)
        return Response(PublicOrderSerializer(order).data)


class PublicQrOrderCreateView(PublicOrderCreateView):
    require_table = True
