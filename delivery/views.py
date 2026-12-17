from decimal import Decimal, InvalidOperation

from rest_framework import viewsets
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import NotFound, ValidationError

from accounts.permissions import IsOwnerOrManager
from common.mixins import BranchScopedQuerysetMixin
from common.throttling import FailClosedScopedRateThrottle

from .models import CoverageMode, DeliveryArea, DistanceTier, FeeMode, OpeningInterval, PeakSurcharge
from .serializers import (
    DeliveryAreaSerializer,
    DeliverySettingsSerializer,
    DistanceTierSerializer,
    OpeningIntervalSerializer,
    PeakSurchargeSerializer,
)
from .services import (
    check_serviceable,
    get_settings,
    parse_coordinates,
    resolve_public_branch,
)


# -- admin (owner / manager) -----------------------------------------------------


class DeliverySettingsView(APIView):
    """GET the whole configuration with its setup checklist; PATCH to change it."""

    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        return Response(DeliverySettingsSerializer(get_settings(request.user.branch)).data)

    def patch(self, request):
        settings = get_settings(request.user.branch)
        serializer = DeliverySettingsSerializer(settings, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class DeliveryAreaViewSet(BranchScopedQuerysetMixin, viewsets.ModelViewSet):
    queryset = DeliveryArea.objects.all()
    serializer_class = DeliveryAreaSerializer
    permission_classes = [IsOwnerOrManager]

    def perform_create(self, serializer):
        serializer.save(branch=self.request.user.branch)


class _SettingsChildViewSet(viewsets.ModelViewSet):
    """Rows hanging off the requester's own DeliverySettings."""

    permission_classes = [IsOwnerOrManager]

    def get_queryset(self):
        return super().get_queryset().filter(settings__branch=self.request.user.branch)

    def perform_create(self, serializer):
        serializer.save(settings=get_settings(self.request.user.branch))


class DistanceTierViewSet(_SettingsChildViewSet):
    queryset = DistanceTier.objects.all()
    serializer_class = DistanceTierSerializer


class PeakSurchargeViewSet(_SettingsChildViewSet):
    queryset = PeakSurcharge.objects.all()
    serializer_class = PeakSurchargeSerializer


class OpeningIntervalViewSet(BranchScopedQuerysetMixin, viewsets.ModelViewSet):
    queryset = OpeningInterval.objects.all()
    serializer_class = OpeningIntervalSerializer
    permission_classes = [IsOwnerOrManager]

    def get_queryset(self):
        qs = super().get_queryset()
        scope = self.request.query_params.get("scope")
        return qs.filter(scope=scope) if scope else qs

    def perform_create(self, serializer):
        serializer.save(branch=self.request.user.branch)


# -- customer app (public) -------------------------------------------------------


def _optional_int(value, field):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "error.fieldInvalid"})


def _optional_money(value, field):
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValidationError({field: "error.fieldInvalid"})
    if not amount.is_finite() or amount < 0:
        raise ValidationError({field: "error.fieldInvalid"})
    return amount


class DeliveryCheckView(APIView):
    """
    POST {latitude, longitude, [branch], [area], [subtotal]} — "can this
    address be delivered to, and on what terms?" The answer is advisory for the
    app's screens; the order itself re-runs the same check (M3).

    With no `branch` every branch with delivery switched on is considered and
    the nearest one that serves the point is returned.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-delivery-check"

    def post(self, request):
        lat, lng = parse_coordinates(request.data.get("latitude"), request.data.get("longitude"))
        branch = None
        if request.data.get("branch") not in (None, ""):
            branch = resolve_public_branch(request.data.get("branch"))
            if branch is None:
                raise NotFound()
        result = check_serviceable(
            lat, lng,
            branch=branch,
            area_id=_optional_int(request.data.get("area"), "area"),
            subtotal=_optional_money(request.data.get("subtotal"), "subtotal"),
        )
        return Response(result.as_dict())


class DeliveryAreasView(APIView):
    """GET ?branch= — the cities/areas a customer can pick from."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = "menu"

    def get(self, request):
        branch = resolve_public_branch(request.query_params.get("branch"))
        if branch is None:
            raise NotFound()
        settings = get_settings(branch)
        if not settings.delivery_enabled or settings.coverage_mode != CoverageMode.AREAS:
            return Response([])
        show_fee = settings.fee_mode == FeeMode.PER_AREA
        areas = DeliveryArea.objects.filter(branch=branch, is_active=True)
        return Response([
            {
                "id": area.pk, "name_en": area.name_en, "name_ar": area.name_ar, "city": area.city,
                "fee": area.fee if show_fee else None,
                "min_order_amount": area.min_order_amount,
                "eta_minutes": area.eta_minutes,
            }
            for area in areas
        ])
