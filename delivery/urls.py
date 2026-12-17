from django.urls import path
from rest_framework.routers import DefaultRouter

from .board_views import (
    AcceptView,
    AssignRiderView,
    BoardDetailView,
    BoardListView,
    CollectedView,
    DeliveredView,
    FailedView,
    OutForDeliveryView,
    RejectView,
    RiderListView,
    SchedulerHealthView,
)
from .report_views import DeliveryReportView
from .views import (
    DeliveryAreaViewSet,
    DeliverySettingsView,
    DistanceTierViewSet,
    OpeningIntervalViewSet,
    PeakSurchargeViewSet,
)

router = DefaultRouter()
router.register("delivery/areas", DeliveryAreaViewSet, basename="delivery-area")
router.register("delivery/tiers", DistanceTierViewSet, basename="delivery-tier")
router.register("delivery/surcharges", PeakSurchargeViewSet, basename="delivery-surcharge")
router.register("delivery/hours", OpeningIntervalViewSet, basename="delivery-hours")

# Explicit path first so "settings" is never read as a router id.
urlpatterns = [
    path("delivery/settings/", DeliverySettingsView.as_view(), name="delivery-settings"),
    path("delivery/scheduler/", SchedulerHealthView.as_view(), name="delivery-scheduler"),
    path("delivery/reports/", DeliveryReportView.as_view(), name="delivery-reports"),
    path("delivery/riders/", RiderListView.as_view(), name="delivery-riders"),
    path("delivery/orders/", BoardListView.as_view(), name="delivery-orders"),
    path("delivery/orders/<int:pk>/", BoardDetailView.as_view(), name="delivery-order-detail"),
    path("delivery/orders/<int:pk>/accept/", AcceptView.as_view(), name="delivery-order-accept"),
    path("delivery/orders/<int:pk>/reject/", RejectView.as_view(), name="delivery-order-reject"),
    path("delivery/orders/<int:pk>/assign-rider/", AssignRiderView.as_view(), name="delivery-order-assign"),
    path("delivery/orders/<int:pk>/out-for-delivery/", OutForDeliveryView.as_view(), name="delivery-order-out"),
    path("delivery/orders/<int:pk>/delivered/", DeliveredView.as_view(), name="delivery-order-delivered"),
    path("delivery/orders/<int:pk>/collected/", CollectedView.as_view(), name="delivery-order-collected"),
    path("delivery/orders/<int:pk>/failed/", FailedView.as_view(), name="delivery-order-failed"),
] + router.urls
