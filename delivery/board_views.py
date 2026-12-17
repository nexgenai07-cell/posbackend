"""
The staff side of mobile-app orders (docs/mobile-app-plan.md §7): the delivery
board, the cashier's accept/reject, rider assignment and the rider's own
out-for-delivery / delivered / failed buttons.

A rider sees and acts on ONLY the orders assigned to them (or, for "out for
delivery", an unassigned order they pick up themselves).
"""

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Staff, StaffRole
from accounts.permissions import IsCashierStaff, IsDeliveryStaff, IsOwnerOrManager
from common.pagination import DefaultPagination
from orders.models import Order, OrderSource

from .models import DeliveryStatus, DeliveryTick, Fulfillment
from .orders import (
    OrderRefused,
    accept_order,
    assign_rider,
    mark_collected,
    mark_delivered,
    mark_failed,
    mark_out_for_delivery,
    overdue_count,
    reject_order,
)
from .tracking import app_order_payload

_ACTIVE = [DeliveryStatus.AWAITING_PAYMENT, DeliveryStatus.PLACED, DeliveryStatus.ACCEPTED,
           DeliveryStatus.PREPARING, DeliveryStatus.READY, DeliveryStatus.OUT_FOR_DELIVERY,
           DeliveryStatus.READY_FOR_PICKUP]


def _board_orders(user):
    qs = (Order.objects.filter(branch=user.branch, source=OrderSource.APP)
          .select_related("delivery_info__rider", "customer").prefetch_related("items", "payments")
          .order_by("-id"))
    if user.role == StaffRole.RIDER:
        qs = qs.filter(delivery_info__rider=user)
    return qs


def _payload(order):
    data = app_order_payload(order, staff=True)
    info = order.delivery_info
    # Computed here so the board never works it out from timestamps itself.
    data["is_overdue"] = bool(info.accept_by and info.accept_by <= timezone.now()
                              and info.delivery_status == DeliveryStatus.PLACED)
    return data


class BoardListView(APIView):
    """GET ?status=a&status=b &fulfillment= &rider=<id|me> &active=1 &search=<order number>"""

    permission_classes = [IsDeliveryStaff]

    def get(self, request):
        params = request.query_params
        qs = _board_orders(request.user)
        statuses = params.getlist("status")
        if statuses:
            qs = qs.filter(delivery_info__delivery_status__in=statuses)
        elif params.get("active") == "1":
            qs = qs.filter(delivery_info__delivery_status__in=_ACTIVE)
        if params.get("fulfillment") in Fulfillment.values:
            qs = qs.filter(delivery_info__fulfillment=params["fulfillment"])
        rider = params.get("rider")
        if rider == "me":
            qs = qs.filter(delivery_info__rider=request.user)
        elif rider and rider.isdigit():
            qs = qs.filter(delivery_info__rider_id=int(rider))
        search = (params.get("search") or "").strip().lstrip("#")
        if search.isdigit():
            qs = qs.filter(pk=int(search))
        pager = DefaultPagination()
        page = pager.paginate_queryset(qs, request, view=self)
        return pager.get_paginated_response([_payload(order) for order in page])


class BoardDetailView(APIView):
    permission_classes = [IsDeliveryStaff]

    def get(self, request, pk):
        return Response(_payload(get_object_or_404(_board_orders(request.user), pk=pk)))


class _BoardAction(APIView):
    """One button on the board. Subclasses set the permission and `run`."""

    permission_classes = [IsDeliveryStaff]

    def run(self, request, order):
        raise NotImplementedError

    def post(self, request, pk):
        order = get_object_or_404(Order.objects.filter(branch=request.user.branch, source=OrderSource.APP), pk=pk)
        if request.user.role == StaffRole.RIDER and not self.rider_may_act(request.user, order):
            return Response({"error": "error.forbidden"}, status=status.HTTP_403_FORBIDDEN)
        try:
            self.run(request, order)
        except OrderRefused as exc:
            return Response({"error": exc.code, **exc.extra}, status=exc.status_code)
        return Response(_payload(_board_orders(request.user).get(pk=pk)))

    def rider_may_act(self, rider, order):
        return order.delivery_info.rider_id == rider.pk


class AcceptView(_BoardAction):
    permission_classes = [IsCashierStaff]

    def run(self, request, order):
        accept_order(order, request.user)


class RejectView(_BoardAction):
    permission_classes = [IsCashierStaff]

    def run(self, request, order):
        reason = str(request.data.get("reason", "")).strip()[:500]
        if not reason:
            raise OrderRefused("error.cancelReasonRequired", 400)
        reject_order(order, request.user, reason)


class AssignRiderView(_BoardAction):
    permission_classes = [IsCashierStaff]

    def run(self, request, order):
        assign_rider(order, request.data.get("rider"), request.user)


class OutForDeliveryView(_BoardAction):
    def rider_may_act(self, rider, order):
        # A rider may also pick up an order nobody has been assigned yet.
        return order.delivery_info.rider_id in (None, rider.pk)

    def run(self, request, order):
        mark_out_for_delivery(order, request.user)


class DeliveredView(_BoardAction):
    """POST {cash_tendered?} — cash on delivery is taken here."""

    def run(self, request, order):
        mark_delivered(order, request.user, request.data.get("cash_tendered"))


class CollectedView(_BoardAction):
    """POST {cash_tendered?} — the customer collected a pickup order."""

    permission_classes = [IsCashierStaff]

    def run(self, request, order):
        mark_collected(order, request.user, request.data.get("cash_tendered"))


class FailedView(_BoardAction):
    def run(self, request, order):
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise OrderRefused("error.failureReasonRequired", 400)
        mark_failed(order, request.user, reason)


class RiderListView(APIView):
    permission_classes = [IsCashierStaff]

    def get(self, request):
        riders = Staff.objects.filter(branch=request.user.branch, role=StaffRole.RIDER, is_active=True)
        active = {}
        for rider_id in (Order.objects.filter(
                branch=request.user.branch, source=OrderSource.APP,
                delivery_info__delivery_status=DeliveryStatus.OUT_FOR_DELIVERY,
        ).values_list("delivery_info__rider_id", flat=True)):
            active[rider_id] = active.get(rider_id, 0) + 1
        return Response([{"id": r.pk, "name": r.name, "out_for_delivery": active.get(r.pk, 0)} for r in riders])


class SchedulerHealthView(APIView):
    """Is `delivery_tick` running? Shown on the settings screen. There is no
    "too old" threshold here: the proof is orders sitting past their deadline."""

    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        tick = DeliveryTick.objects.filter(pk=1).first()
        return Response({
            "last_run_at": tick.last_run_at if tick else None,
            "overdue_orders": overdue_count(),
        })
