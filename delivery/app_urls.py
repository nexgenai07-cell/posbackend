"""Customer-app delivery endpoints, mounted at /api/app/delivery/ (config/urls.py)."""

from django.urls import path

from .views import DeliveryAreasView, DeliveryCheckView

urlpatterns = [
    path("check/", DeliveryCheckView.as_view(), name="app-delivery-check"),
    path("areas/", DeliveryAreasView.as_view(), name="app-delivery-areas"),
]
