"""
Staff view of the mobile-app customers (docs/mobile-app-plan.md §6.1, §7):
accounts, block/unblock, deleting an account on request, the "possible
duplicates" list and the logged, never-automatic "Merge customers" action.
Owner/manager only, and only accounts that have a customer record at the
requester's branch.
"""

from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsOwnerOrManager
from common.pagination import DefaultPagination

from .models import Customer, CustomerAccount, CustomerMergeLog, MarketingConsent
from .services import delete_account, phone_key


def _accounts(branch):
    return (CustomerAccount.objects.filter(branch_customers__branch=branch, branch_customers__is_deleted=False)
            .distinct())


def _row(account, branch):
    customers = Customer.all_objects.filter(branch=branch, account=account)
    stats = customers.aggregate(orders=Count("orders", filter=Q(orders__source="app"), distinct=True),
                                last=Max("last_order_at"))
    return {
        "id": account.pk, "name": account.name, "phone": account.phone,
        "phone_verified": account.phone_verified_at is not None,
        "marketing_consent": account.marketing_consent, "language": account.language,
        "is_blocked": account.is_blocked, "blocked_reason": account.blocked_reason,
        "created_at": account.created_at, "last_login_at": account.last_login_at,
        "order_count": stats["orders"], "last_order_at": stats["last"],
    }


class AppCustomerListView(APIView):
    """GET ?search= &blocked=1 &verified=1|0"""

    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        branch = request.user.branch
        qs = _accounts(branch).order_by("-id")
        params = request.query_params
        search = (params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(phone__icontains=search))
        if params.get("blocked") == "1":
            qs = qs.filter(is_blocked=True)
        if params.get("verified") in ("0", "1"):
            qs = qs.filter(phone_verified_at__isnull=params["verified"] == "0")
        pager = DefaultPagination()
        page = pager.paginate_queryset(qs, request, view=self)
        return pager.get_paginated_response([_row(account, branch) for account in page])


class AppCustomerDetailView(APIView):
    permission_classes = [IsOwnerOrManager]

    def get(self, request, pk):
        from orders.charges import delivery_fee  # noqa: F401  (kept with the other money helpers)
        from orders.models import Order, OrderItemStatus

        branch = request.user.branch
        account = get_object_or_404(_accounts(branch), pk=pk)
        orders = (Order.objects.filter(branch=branch, customer__account=account, source="app")
                  .select_related("delivery_info").prefetch_related("items").order_by("-id")[:50])
        rows = []
        for order in orders:
            info = getattr(order, "delivery_info", None)
            items = sum((i.price_snapshot * i.quantity for i in order.items.all()
                         if i.status != OrderItemStatus.VOIDED), 0)
            rows.append({
                "id": order.pk, "order_number": order.order_number, "status": order.status,
                "delivery_status": info.delivery_status if info else None,
                "fulfillment": info.fulfillment if info else None,
                "total": items + (info.delivery_fee if info and order.status != "cancelled" else 0),
                "opened_at": order.opened_at,
            })
        addresses = [{
            "id": a.pk, "label": a.label, "address_line": a.address_line, "building": a.building,
            "floor": a.floor, "apartment": a.apartment, "latitude": a.latitude, "longitude": a.longitude,
        } for a in account.addresses.all()]
        return Response({**_row(account, branch), "addresses": addresses, "orders": rows})


class AppCustomerBlockView(APIView):
    """POST {reason?} blocks; DELETE unblocks. A blocked customer can still browse but cannot order."""

    permission_classes = [IsOwnerOrManager]

    def post(self, request, pk):
        account = get_object_or_404(_accounts(request.user.branch), pk=pk)
        account.is_blocked = True
        account.blocked_at = timezone.now()
        account.blocked_reason = str(request.data.get("reason", "")).strip()[:255]
        account.save(update_fields=["is_blocked", "blocked_at", "blocked_reason", "updated_at"])
        return Response(_row(account, request.user.branch))

    def delete(self, request, pk):
        account = get_object_or_404(_accounts(request.user.branch), pk=pk)
        account.is_blocked = False
        account.blocked_at = None
        account.blocked_reason = ""
        account.save(update_fields=["is_blocked", "blocked_at", "blocked_reason", "updated_at"])
        return Response(_row(account, request.user.branch))


class AppCustomerDeleteView(APIView):
    """POST — delete an account at the customer's request (the app also lets them do it themselves).
    Same effect as the customer's own deletion: personal data removed, accounting rows kept."""

    permission_classes = [IsOwnerOrManager]

    def post(self, request, pk):
        account = get_object_or_404(_accounts(request.user.branch), pk=pk)
        delete_account(account)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _duplicate_groups(branch):
    groups = defaultdict(list)
    for customer in Customer.objects.filter(branch=branch).annotate(order_total=Count("orders")):
        key = phone_key(customer.phone)
        if key:
            groups[key].append(customer)
    return [(key, rows) for key, rows in groups.items() if len(rows) > 1]


class DuplicateCustomersView(APIView):
    """GET — read-only list of branch customer rows that share a phone number. Nothing is merged here."""

    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        out = []
        for key, rows in _duplicate_groups(request.user.branch):
            out.append({
                "phone_key": key,
                "rows": [{
                    "id": c.pk, "name": c.name, "phone": c.phone, "orders": c.order_total,
                    "has_account": c.account_id is not None,
                    "account_verified": bool(c.account_id and c.account.phone_verified_at),
                    "marketing_consent": c.marketing_consent, "last_order_at": c.last_order_at,
                } for c in rows],
            })
        return Response(out)


class MergeRefused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def merge_customers(branch, keep_id, merge_ids, staff):
    """Fold branch customer rows that share a phone number into one, moving their orders, bills and
    reviews, and write the log. Two rows that belong to two different app accounts are never merged."""
    from orders.models import Bill, Order
    from reviews.models import Review

    with transaction.atomic():
        wanted = {int(keep_id), *(int(i) for i in merge_ids)}
        rows = {c.pk: c for c in Customer.all_objects.select_for_update().filter(branch=branch, pk__in=wanted)}
        if len(rows) != len(wanted) or int(keep_id) in {int(i) for i in merge_ids} or not merge_ids:
            raise MergeRefused("error.mergeInvalid")
        keep = rows[int(keep_id)]
        others = [rows[int(i)] for i in merge_ids]
        if len({phone_key(c.phone) for c in rows.values()}) != 1 or not phone_key(keep.phone):
            raise MergeRefused("error.mergeDifferentPhones")

        accounts = [c.account_id for c in others if c.account_id]
        if len(set(accounts)) > 1 or (keep.account_id and accounts and set(accounts) != {keep.account_id}):
            raise MergeRefused("error.mergeAccountConflict")

        moved_account = None
        for other in others:  # free the (branch, account) slot before the keeper takes it
            if other.account_id and not keep.account_id:
                moved_account = other.account_id
                other.account = None
                other.save(update_fields=["account", "updated_at"])
        counts = {"orders": 0, "bills": 0, "reviews": 0}
        try:
            for other in others:
                counts["orders"] += Order.objects.filter(customer=other).update(customer=keep)
                counts["bills"] += Bill.objects.filter(customer=other).update(customer=keep)
                counts["reviews"] += Review.all_objects.filter(customer=other).update(customer=keep)
        except IntegrityError:
            raise MergeRefused("error.mergeBillConflict")

        if moved_account:
            keep.account_id = moved_account
        states = {c.marketing_consent for c in rows.values()}
        if MarketingConsent.OPTED_OUT in states and keep.marketing_consent != MarketingConsent.OPTED_OUT:
            keep.marketing_consent, keep.consent_changed_at = MarketingConsent.OPTED_OUT, timezone.now()
        elif keep.marketing_consent == MarketingConsent.UNKNOWN and MarketingConsent.OPTED_IN in states:
            keep.marketing_consent, keep.consent_changed_at = MarketingConsent.OPTED_IN, timezone.now()
        dates = [c.last_order_at for c in rows.values() if c.last_order_at]
        keep.last_order_at = max(dates) if dates else None
        keep.save()

        phones = [other.phone for other in others]
        for other in others:
            other.is_deleted = True
            other.phone = f"merged-{other.pk}"  # frees the number; a restore can never match it
            other.save(update_fields=["is_deleted", "phone", "updated_at"])
        return CustomerMergeLog.objects.create(
            branch=branch, kept=keep, merged_ids=[o.pk for o in others], merged_phones=phones,
            orders_moved=counts["orders"], bills_moved=counts["bills"], reviews_moved=counts["reviews"], merged_by=staff,
        )


class MergeCustomersView(APIView):
    """POST {keep: <customer id>, merge: [<customer id>, ...]} — explicit and logged; never automatic."""

    permission_classes = [IsOwnerOrManager]

    def post(self, request):
        keep, merge = request.data.get("keep"), request.data.get("merge")
        if not isinstance(merge, list) or keep in (None, ""):
            return Response({"error": "error.mergeInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            log = merge_customers(request.user.branch, keep, merge, request.user)
        except MergeRefused as exc:
            return Response({"error": exc.code}, status=status.HTTP_409_CONFLICT)
        except (TypeError, ValueError):
            return Response({"error": "error.mergeInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"log": log.pk, "kept": log.kept_id, "merged": log.merged_ids,
                         "orders_moved": log.orders_moved, "bills_moved": log.bills_moved,
                         "reviews_moved": log.reviews_moved})


class MergeLogView(APIView):
    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        logs = CustomerMergeLog.objects.filter(branch=request.user.branch).select_related("merged_by")[:100]
        return Response([{
            "id": log.pk, "kept": log.kept_id, "merged": log.merged_ids, "phones": log.merged_phones,
            "orders_moved": log.orders_moved, "bills_moved": log.bills_moved, "reviews_moved": log.reviews_moved,
            "by": log.merged_by.name if log.merged_by_id else None, "at": log.created_at,
        } for log in logs])
