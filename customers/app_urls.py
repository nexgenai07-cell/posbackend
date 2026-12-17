"""Customer mobile app account endpoints, mounted at /api/app/ (config/urls.py)."""

from django.urls import path
from rest_framework.routers import DefaultRouter

from .app_views import AddressViewSet, MeView, OtpRequestView, OtpVerifyView, RefreshView, RegisterView

router = DefaultRouter()
router.register("addresses", AddressViewSet, basename="app-address")

urlpatterns = [
    path("auth/register/", RegisterView.as_view(), name="app-register"),
    path("auth/otp/request/", OtpRequestView.as_view(), name="app-otp-request"),
    path("auth/otp/verify/", OtpVerifyView.as_view(), name="app-otp-verify"),
    path("auth/refresh/", RefreshView.as_view(), name="app-refresh"),
    path("me/", MeView.as_view(), name="app-me"),
] + router.urls
