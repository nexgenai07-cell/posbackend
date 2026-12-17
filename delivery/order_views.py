"""
The customer app's order endpoints, mounted at /api/app/orders/ (docs/mobile-app-plan.md §6.9).
"""

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from customers.app_auth import CustomerJWTAuthentication, IsCustomerAccount
from common.throttling import FailClosedScopedRateThrottle
from orders import moyasar
from orders.models import Order, OrderSource

from .models import DeliveryStatus, Fulfillment, PaymentChoice
from .orders import (
    OrderRefused,
    cancel_by_customer,
    create_app_order,
    start_online_payment,
    verify_online_payment,
)
from .services import get_settings
from .tracking import app_order_payload


class CreateOrderSerializer(serializers.Serializer):
    # The app makes one per attempt and reuses it on a retry; the same id never
    # makes a second order (orders.CustomerOrderSubmission).
    request_id = serializers.CharField(max_length=100)
    fulfillment = serializers.ChoiceField(choices=Fulfillment.choices)
    payment_choice = serializers.ChoiceField(choices=PaymentChoice.choices)
    items = serializers.ListField(child=serializers.DictField(), allow_empty=False)
    branch = serializers.IntegerField(required=False)
    # Delivery: a saved address of this account, or the fields below.
    address = serializers.IntegerField(required=False)
    area = serializers.IntegerField(required=False, allow_null=True)
    latitude = serializers.FloatField(required=False)
    longitude = serializers.FloatField(required=False)
    address_line = serializers.CharField(max_length=255, required=False, allow_blank=True)
    building = serializers.CharField(max_length=120, required=False, allow_blank=True)
    floor = serializers.CharField(max_length=60, required=False, allow_blank=True)
    apartment = serializers.CharField(max_length=60, required=False, allow_blank=True)
    notes = serializers.CharField(max_length=500, required=False, allow_blank=True)


def _refusal(exc):
    return Response({"error": exc.code, **exc.extra}, status=exc.status_code)


def _own_orders(account):
    return (Order.objects.filter(customer__account=account, source=OrderSource.APP)
            .select_related("delivery_info__rider", "customer").prefetch_related("items", "payments")
            .order_by("-id"))


class _CustomerView(APIView):
    authentication_classes = [CustomerJWTAuthentication]
    permission_classes = [IsCustomerAccount]

    def own_order(self, request, pk):
        return get_object_or_404(_own_orders(request.user), pk=pk)


class OrderListCreateView(_CustomerView):
    def get_throttles(self):
        # Only placing an order is rate-limited by the fail-closed scope.
        if self.request.method == "POST":
            self.throttle_scope = "app-order"
            return [FailClosedScopedRateThrottle()]
        return []

    def get(self, request):
        return Response([app_order_payload(order) for order in _own_orders(request.user)[:50]])

    def post(self, request):
        serializer = CreateOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                order, created = create_app_order(request.user, serializer.validated_data)
        except OrderRefused as exc:
            return _refusal(exc)
        order = _own_orders(request.user).get(pk=order.pk)
        return Response(app_order_payload(order), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class OrderDetailView(_CustomerView):
    def get(self, request, pk):
        return Response(app_order_payload(self.own_order(request, pk)))


class OrderCancelView(_CustomerView):
    """Before the cashier accepts only; an online payment is refunded by itself."""

    def post(self, request, pk):
        order = self.own_order(request, pk)
        try:
            cancel_by_customer(order, request.user)
        except OrderRefused as exc:
            return _refusal(exc)
        return Response(app_order_payload(self.own_order(request, pk)))


class ReviewSerializer(serializers.Serializer):
    rating = serializers.IntegerField(min_value=1, max_value=5)
    delivery_rating = serializers.IntegerField(min_value=1, max_value=5, required=False, allow_null=True)
    comment = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")


class OrderReviewView(_CustomerView):
    """POST {rating, [delivery_rating], [comment]} — once, after the order was
    delivered or collected. Saved as pending: the owner approves it before the
    public sees it, exactly like a guest review at the table."""

    throttle_scope = "review"

    def post(self, request, pk):
        from reviews.models import Review, ReviewSource, ReviewStatus
        from realtime.publisher import publish_event

        order = self.own_order(request, pk)
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if order.delivery_info.delivery_status not in (DeliveryStatus.DELIVERED, DeliveryStatus.COLLECTED):
            return Response({"error": "error.reviewNotAllowedYet"}, status=status.HTTP_409_CONFLICT)
        if Review.all_objects.filter(order=order).exists():
            return Response({"error": "error.alreadyReviewed"}, status=status.HTTP_409_CONFLICT)
        review = Review.objects.create(
            branch=order.branch, order=order, customer=order.customer, name=request.user.name or order.delivery_info.customer_name,
            rating=data["rating"], delivery_rating=data.get("delivery_rating"), comment=data["comment"].strip(),
            source=ReviewSource.APP, status=ReviewStatus.PENDING,
        )
        publish_event(review.branch_id, "review:created", review.pk)
        # The owner's own threshold (empty = no alert).
        threshold = get_settings(order.branch).low_rating_threshold
        if threshold and review.rating <= threshold:
            from accounts.models import StaffRole
            from .orders import _staff_notify
            _staff_notify(order, "review:low_rating", {StaffRole.OWNER, StaffRole.MANAGER},
                          rating=review.rating, review_id=review.pk)
        return Response(app_order_payload(self.own_order(request, pk)), status=status.HTTP_201_CREATED)


class _PayView(_CustomerView):
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-order-pay"


class OrderPayView(_PayView):
    """POST {callback_url?} — what the app needs to take the card payment."""

    def post(self, request, pk):
        order = self.own_order(request, pk)
        callback = str(request.data.get("callback_url") or "")[:500]
        try:
            return Response(start_online_payment(order, callback))
        except OrderRefused as exc:
            return _refusal(exc)


class OrderPayVerifyView(_PayView):
    """POST {payment_id}. Moyasar, not the app, says whether it was paid; the
    webhook reaches the same result if the customer closes the app first."""

    def post(self, request, pk):
        order = self.own_order(request, pk)
        payment_id = str(request.data.get("payment_id") or "").strip()
        if not payment_id:
            return Response({"error": "error.paymentIdRequired"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            outcome = verify_online_payment(order, payment_id)
        except OrderRefused as exc:
            return _refusal(exc)
        except moyasar.MoyasarPaymentNotFound:
            return Response({"error": "error.paymentVerificationFailed"}, status=status.HTTP_404_NOT_FOUND)
        except moyasar.MoyasarNotConfigured:
            return Response({"error": "error.paymentsNotConfigured"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except moyasar.MoyasarUnreachable:
            return Response({"error": "error.paymentGatewayUnreachable"}, status=status.HTTP_502_BAD_GATEWAY)
        data = app_order_payload(self.own_order(request, pk))
        data["result"] = outcome
        return Response(data)
