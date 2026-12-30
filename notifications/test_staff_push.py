from unittest import mock

from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import Staff, StaffRole
from branches.models import Branch

from . import staff_push
from .models import StaffDeviceToken


class StaffDeviceTests(TransactionTestCase):
    def setUp(self):
        branch = Branch.objects.create(name_en="Main", name_ar="الرئيسي")
        self.staff = Staff.objects.create(branch=branch, name="Ali", username="ali", role=StaffRole.WAITER)

    def test_anonymous_cannot_register(self):
        response = APIClient().post("/api/staff-devices/", {"token": "ExponentPushToken[a]"}, format="json")
        self.assertEqual(response.status_code, 401)

    def test_register_and_remove(self):
        client = APIClient()
        client.force_authenticate(self.staff)
        self.assertEqual(client.post("/api/staff-devices/", {"token": "t1", "platform": "android"}, format="json").status_code, 204)
        self.assertEqual(StaffDeviceToken.objects.get().staff, self.staff)
        self.assertEqual(client.delete("/api/staff-devices/", {"token": "t1"}, format="json").status_code, 204)
        self.assertFalse(StaffDeviceToken.objects.exists())

    @override_settings(EXPO_PUSH_URL="https://push.invalid")
    def test_only_actionable_events_are_sent(self):
        StaffDeviceToken.objects.create(staff=self.staff, token="t1")
        with mock.patch.object(staff_push.threading, "Thread") as thread:
            staff_push.push_staff_event(self.staff.pk, "order:admin_update", {})
            thread.assert_not_called()
            staff_push.push_staff_event(self.staff.pk, "order:assigned", {"order_id": 1, "order_number": "ORD-1"})
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"][0][0]["to"], "t1")


class WaiterOptionsTests(TransactionTestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="Main", name_ar="الرئيسي")
        self.waiter = self.person("w", StaffRole.WAITER)

    def person(self, username, role):
        return Staff.objects.create(branch=self.branch, name=username, username=username, role=role)

    def get_as(self, staff):
        client = APIClient()
        client.force_authenticate(staff)
        return client.get("/api/waiters/")

    def test_cashier_gets_only_id_and_name(self):
        response = self.get_as(self.person("c", StaffRole.CASHIER))
        self.assertEqual(response.data, [{"id": self.waiter.pk, "name": "w"}])

    def test_waiter_is_refused(self):
        self.assertEqual(self.get_as(self.waiter).status_code, 403)
