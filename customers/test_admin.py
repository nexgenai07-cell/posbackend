"""The staff side of mobile-app customers: listing, blocking, deleting, duplicates and the logged merge (§6.1)."""

from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Staff, StaffRole
from branches.models import Branch
from orders.models import Order

from .models import Customer, CustomerAccount, CustomerAddress, CustomerMergeLog, MarketingConsent
from .services import customer_for_account, find_or_create_customer, phone_key


def account(phone, name="Ali", **fields):
    return CustomerAccount.objects.create(phone=phone, phone_key=phone_key(phone), name=name, **fields)


class AppCustomerAdminTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.other_branch = Branch.objects.create(name_en="Other", name_ar="Other")
        self.manager = Staff.objects.create(branch=self.branch, name="M", role=StaffRole.MANAGER, password_hash="x")
        self.waiter = Staff.objects.create(branch=self.branch, name="W", role=StaffRole.WAITER, password_hash="x")
        self.client = APIClient()
        self.client.force_authenticate(user=self.manager)
        self.ali = account("0501234567", "Ali")
        self.sara = account("0509999999", "Sara")
        customer_for_account(self.branch, self.ali)
        customer_for_account(self.other_branch, self.sara)  # not this branch's customer

    def test_only_this_branchs_accounts_are_listed_and_only_to_owner_or_manager(self):
        names = [row["name"] for row in self.client.get("/api/app-customers/").data["results"]]
        self.assertEqual(names, ["Ali"])
        self.assertEqual(self.client.get("/api/app-customers/?search=0501").data["count"], 1)
        self.assertEqual(self.client.get("/api/app-customers/?search=zzz").data["count"], 0)
        waiter = APIClient()
        waiter.force_authenticate(user=self.waiter)
        self.assertEqual(waiter.get("/api/app-customers/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/app-customers/{self.sara.pk}/").status_code, 404)

    def test_detail_shows_addresses_and_history(self):
        CustomerAddress.objects.create(account=self.ali, latitude="24.7", longitude="46.6", address_line="Street 1", label="Home")
        data = self.client.get(f"/api/app-customers/{self.ali.pk}/").data
        self.assertEqual(data["addresses"][0]["address_line"], "Street 1")
        self.assertEqual(data["orders"], [])
        self.assertFalse(data["phone_verified"])

    def test_block_and_unblock(self):
        blocked = self.client.post(f"/api/app-customers/{self.ali.pk}/block/", {"reason": "fake orders"}, format="json")
        self.assertEqual((blocked.status_code, blocked.data["is_blocked"]), (200, True))
        self.ali.refresh_from_db()
        self.assertEqual((self.ali.is_blocked, self.ali.blocked_reason), (True, "fake orders"))
        self.assertEqual(self.client.get("/api/app-customers/?blocked=1").data["count"], 1)
        self.assertEqual(self.client.delete(f"/api/app-customers/{self.ali.pk}/block/").data["is_blocked"], False)

    def test_deleting_an_account_on_request_anonymises_it(self):
        self.assertEqual(self.client.post(f"/api/app-customers/{self.ali.pk}/delete/", {}, format="json").status_code, 204)
        row = Customer.all_objects.get(branch=self.branch)
        self.assertTrue(row.phone.startswith("deleted-"))
        self.assertEqual(row.marketing_consent, MarketingConsent.OPTED_OUT)
        self.assertEqual(self.client.get("/api/app-customers/").data["count"], 0)


class DuplicateAndMergeTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.manager = Staff.objects.create(branch=self.branch, name="M", role=StaffRole.MANAGER, password_hash="x")
        self.client = APIClient()
        self.client.force_authenticate(user=self.manager)
        self.till, _ = find_or_create_customer(self.branch, "0501234567", "At the till")
        self.till.marketing_consent = MarketingConsent.OPTED_IN
        self.till.save()
        self.app_account = account("0501234567", "Ali", marketing_consent=MarketingConsent.OPTED_OUT, consent_changed_at=timezone.now())
        self.app_row = customer_for_account(self.branch, self.app_account)

    def make_order(self, customer):
        return Order.objects.create(branch=self.branch, customer=customer, source="app")

    def test_rows_that_share_a_phone_are_listed_and_nothing_is_merged_by_listing(self):
        groups = self.client.get("/api/app-customers/duplicates/").data
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(row["id"] for row in groups[0]["rows"]), sorted([self.till.pk, self.app_row.pk]))
        self.assertEqual(Customer.objects.filter(branch=self.branch).count(), 2)

    def test_a_merge_moves_orders_takes_the_most_restrictive_consent_and_is_logged(self):
        order = self.make_order(self.app_row)
        response = self.client.post("/api/app-customers/merge/", {"keep": self.till.pk, "merge": [self.app_row.pk]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["orders_moved"], 1)
        order.refresh_from_db()
        self.till.refresh_from_db()
        self.assertEqual(order.customer_id, self.till.pk)
        self.assertEqual(self.till.account_id, self.app_account.pk)  # the keeper takes the account
        self.assertEqual(self.till.marketing_consent, MarketingConsent.OPTED_OUT)  # opt-out wins
        self.assertTrue(Customer.all_objects.get(pk=self.app_row.pk).is_deleted)
        log = CustomerMergeLog.objects.get()
        self.assertEqual((log.kept_id, log.merged_ids, log.merged_by_id), (self.till.pk, [self.app_row.pk], self.manager.pk))
        self.assertEqual(self.client.get("/api/app-customers/merges/").data[0]["orders_moved"], 1)
        self.assertEqual(self.client.get("/api/app-customers/duplicates/").data, [])

    def test_different_phones_and_two_different_accounts_are_never_merged(self):
        other, _ = find_or_create_customer(self.branch, "0507777777", "Other")
        refused = self.client.post("/api/app-customers/merge/", {"keep": self.till.pk, "merge": [other.pk]}, format="json")
        self.assertEqual((refused.status_code, refused.data["error"]), (409, "error.mergeDifferentPhones"))

        second = account("0501234567", "Ali again")
        second_row = customer_for_account(self.branch, second)
        conflict = self.client.post("/api/app-customers/merge/", {"keep": self.app_row.pk, "merge": [second_row.pk]}, format="json")
        self.assertEqual((conflict.status_code, conflict.data["error"]), (409, "error.mergeAccountConflict"))
        self.assertFalse(CustomerMergeLog.objects.exists())

    def test_bad_requests_are_refused(self):
        for body in ({}, {"keep": self.till.pk}, {"keep": self.till.pk, "merge": []},
                     {"keep": self.till.pk, "merge": [self.till.pk]}, {"keep": self.till.pk, "merge": [999999]}):
            self.assertIn(self.client.post("/api/app-customers/merge/", body, format="json").status_code, (400, 409))
