"""Customer-app order endpoints, mounted at /api/app/orders/ (config/urls.py)."""

from django.urls import path

from .order_views import (
    OrderCancelView,
    OrderDetailView,
    OrderListCreateView,
    OrderPayVerifyView,
    OrderPayView,
    OrderReviewView,
)

urlpatterns = [
    path("", OrderListCreateView.as_view(), name="app-orders"),
    path("<int:pk>/", OrderDetailView.as_view(), name="app-order-detail"),
    path("<int:pk>/cancel/", OrderCancelView.as_view(), name="app-order-cancel"),
    path("<int:pk>/review/", OrderReviewView.as_view(), name="app-order-review"),
    path("<int:pk>/pay/", OrderPayView.as_view(), name="app-order-pay"),
    path("<int:pk>/pay/verify/", OrderPayVerifyView.as_view(), name="app-order-pay-verify"),
]
