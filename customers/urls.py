from django.urls import path
from rest_framework.routers import DefaultRouter

from .admin_views import (
    AppCustomerBlockView,
    AppCustomerDeleteView,
    AppCustomerDetailView,
    AppCustomerListView,
    DuplicateCustomersView,
    MergeCustomersView,
    MergeLogView,
)
from .views import CustomerViewSet

router = DefaultRouter()
router.register("customers", CustomerViewSet, basename="customer")

# Explicit paths first so "app-customers" is never read as a router id.
urlpatterns = [
    path("app-customers/", AppCustomerListView.as_view(), name="app-customers"),
    path("app-customers/duplicates/", DuplicateCustomersView.as_view(), name="app-customers-duplicates"),
    path("app-customers/merge/", MergeCustomersView.as_view(), name="app-customers-merge"),
    path("app-customers/merges/", MergeLogView.as_view(), name="app-customers-merges"),
    path("app-customers/<int:pk>/", AppCustomerDetailView.as_view(), name="app-customer-detail"),
    path("app-customers/<int:pk>/block/", AppCustomerBlockView.as_view(), name="app-customer-block"),
    path("app-customers/<int:pk>/delete/", AppCustomerDeleteView.as_view(), name="app-customer-delete"),
] + router.urls
