"""
Mobile-app orders end to end (docs/mobile-app-plan.md, Milestones 3a/3b).

Moyasar is never called: `fetch_payment`, `refund_payment` and `is_configured`
are patched, so the suite is offline. Every limit, fee and deadline below is a
TEST value typed into the settings, as an owner would; none is a default.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Staff, StaffRole
from branches.models import Branch
from catalog.models import Category, Product
from common.throttling import FailClosedScopedRateThrottle
from customers.app_auth import issue_tokens
from customers.models import CustomerAccount
from customers.services import phone_key
from inventory.models import InventoryItem, RecipeItem
from orders import billing, moyasar
from orders.models import (
    Bill,
    BillStatus,
    MoyasarPayment,
    MoyasarRefund,
    Order,
    OrderItemStatus,
    OrderStatus,
    Payment,
    PaymentStatus,
)
from orders.serializers import OrderSerializer
from orders.workflow import recompute_order_status_from_items

from .models import DeliveryStatus, OrderDelivery
from .orders import run_tick
from .tests import BRANCH_LAT, NEAR, FAR, configure

RATES = {"app-order": "1000/min", "app-order-pay": "1000/min"}
PRICE = Decimal("25.00")  # a test price, set on the product below


class AppOrderBase(TestCase):
    def setUp(self):
        patcher = mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, RATES)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.branch = Branch.objects.create(name_en="Main", name_ar="Main")
        self.delivery_settings = configure(self.branch)
        category = Category.objects.create(branch=self.branch, name_en="Food", name_ar="Food")
        self.product = Product.objects.create(
            branch=self.branch, category=category, name_en="Burger", name_ar="Burger",
            price=PRICE, cost_price=Decimal("8.00"),
        )
        stock = InventoryItem.objects.create(branch=self.branch, name="Beef", unit="g", current_stock=Decimal("100000"))
        RecipeItem.objects.create(product=self.product, inventory_item=stock, quantity=Decimal("1"), unit="g")

        self.cashier = self.staff("Cashier", StaffRole.CASHIER)
        self.manager = self.staff("Manager", StaffRole.MANAGER)
        self.waiter = self.staff("Waiter", StaffRole.WAITER)
        self.rider = self.staff("Rider", StaffRole.RIDER)
        self.other_rider = self.staff("Rider2", StaffRole.RIDER)

        self.account = self.make_account("0501234567", "Ali")
        self.client = self.customer(self.account)
        self.counter = 0

    # -- helpers -----------------------------------------------------------
    def staff(self, name, role):
        member = Staff(branch=self.branch, name=name, role=role)
        member.set_password("Passw0rd!x")
        member.save()
        return member

    def make_account(self, phone, name):
        return CustomerAccount.objects.create(phone=phone, phone_key=phone_key(phone), name=name)

    def customer(self, account):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account)['access']}")
        return client

    def as_staff(self, member):
        client = APIClient()
        client.force_authenticate(user=member)
        return client

    def body(self, **overrides):
        self.counter += 1
        payload = {
            "request_id": f"req-{self.counter}", "fulfillment": "delivery", "payment_choice": "cod",
            "items": [{"product": self.product.pk, "quantity": 2}],
            "latitude": NEAR[0], "longitude": NEAR[1], "address_line": "Street 1",
        }
        payload.update(overrides)
        return payload

    def place(self, client=None, **overrides):
        return (client or self.client).post("/api/app/orders/", self.body(**overrides), format="json")

    def order_of(self, response):
        return Order.objects.get(pk=response.data["id"])

    def accept(self, order):
        return self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/accept/")

    def make_ready(self, order):
        order.items.exclude(status=OrderItemStatus.VOIDED).update(status=OrderItemStatus.READY)
        order.refresh_from_db()
        recompute_order_status_from_items(order, None)
        order.refresh_from_db()


class PlacingTests(AppOrderBase):
    def test_a_cash_delivery_order_waits_for_the_cashier_with_the_servers_own_fee(self):
        response = self.place()
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data
        self.assertEqual(data["delivery_status"], DeliveryStatus.PLACED)
        self.assertEqual(data["items_total"], Decimal("50.00"))
        self.assertEqual(data["delivery_fee"], Decimal("10.00"))
        self.assertEqual(data["total"], Decimal("60.00"))
        self.assertTrue(data["can_cancel"])
        self.assertIsNotNone(data["accept_by"])
        order = self.order_of(response)
        self.assertEqual((order.source, order.status), ("app", OrderStatus.PENDING_CASHIER))
        self.assertIsNone(order.table_id)
        info = order.delivery_info
        self.assertEqual(info.delivery_fee, Decimal("10.00"))
        self.assertAlmostEqual(float(info.distance_km), 4.0, delta=0.05)
        self.assertEqual(info.accept_by - info.placed_at, timedelta(minutes=10))
        self.assertEqual(info.manager_alert_at - info.placed_at, timedelta(minutes=5))

    def test_the_delivery_fee_is_part_of_every_total(self):
        order = self.order_of(self.place())
        self.assertEqual(billing.order_total(order), Decimal("60.00"))
        self.assertEqual(OrderSerializer(order).data["total"], Decimal("60.00"))
        # an order with no delivery details is unchanged
        plain = Order.objects.create(branch=self.branch, source="pos")
        self.assertEqual(billing.order_total(plain), Decimal("0.00"))

    def test_a_retry_with_the_same_request_id_returns_the_same_order(self):
        first = self.place(request_id="same")
        again = self.place(request_id="same")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.data["id"], again.data["id"])
        self.assertEqual(Order.objects.filter(source="app").count(), 1)
        changed = self.place(request_id="same", items=[{"product": self.product.pk, "quantity": 3}])
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.data["error"], "error.idempotencyKeyConflict")

    def test_an_address_outside_the_radius_is_refused_and_leaves_nothing_behind(self):
        response = self.place(latitude=FAR[0], longitude=FAR[1])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"], "error.outOfDeliveryRange")
        self.assertFalse(Order.objects.exists())

    def test_below_the_owners_minimum_is_refused_with_the_minimum(self):
        response = self.place(items=[{"product": self.product.pk, "quantity": 1}])  # 25.00 < 30.00
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"], "error.belowMinimumOrder")
        self.assertEqual(response.data["min_order_amount"], "30.00")
        self.assertFalse(Order.objects.exists())

    def test_the_first_order_has_its_own_cash_limit(self):
        configure(self.branch, cod_max_amount=Decimal("500"), cod_max_amount_first_order=Decimal("55"))
        first = self.place()  # 60.00 > 55.00
        self.assertEqual((first.status_code, first.data["error"]), (409, "error.codLimitExceeded"))
        configure(self.branch, cod_max_amount=Decimal("500"), cod_max_amount_first_order=Decimal("100"))
        self.assertEqual(self.place().status_code, 201)
        configure(self.branch, cod_max_amount=Decimal("59"), cod_max_amount_first_order=Decimal("100"))
        later = self.place()  # not the first any more: 60.00 > 59.00
        self.assertEqual((later.status_code, later.data["error"]), (409, "error.codLimitExceeded"))

    def test_cash_is_refused_when_the_owner_has_not_allowed_it(self):
        configure(self.branch, cod_enabled=False, online_payment_enabled=True, online_payment_window_minutes=15)
        response = self.place()
        self.assertEqual((response.status_code, response.data["error"]), (409, "error.codNotAllowed"))

    def test_pickup_has_no_fee_and_needs_restaurant_hours(self):
        configure(self.branch, pickup_enabled=True)
        closed = self.place(fulfillment="pickup")
        self.assertEqual((closed.status_code, closed.data["error"]), (409, "error.pickupNotConfigured"))
        from .tests import open_every_day
        open_every_day(self.branch, "restaurant")
        response = self.place(fulfillment="pickup", payment_choice="cod")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["delivery_fee"], Decimal("0.00"))
        self.assertEqual(response.data["total"], Decimal("50.00"))
        self.assertIsNone(response.data["address"])

    def test_signed_out_and_foreign_orders_are_not_reachable(self):
        order = self.order_of(self.place())
        self.assertEqual(APIClient().post("/api/app/orders/", self.body(), format="json").status_code, 401)
        other = self.customer(self.make_account("0509999999", "Sara"))
        self.assertEqual(other.get(f"/api/app/orders/{order.pk}/").status_code, 404)
        self.assertEqual(other.post(f"/api/app/orders/{order.pk}/cancel/").status_code, 404)
        self.assertEqual(other.get("/api/app/orders/").data, [])

    def test_placing_refuses_while_its_rate_is_unset(self):
        with mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, {"app-order": ""}):
            response = self.place()
        self.assertEqual((response.status_code, response.data["error"]), (503, "error.throttleNotConfigured"))


class AutoAcceptTests(AppOrderBase):
    def test_auto_accept_sends_the_order_straight_to_the_kitchen(self):
        configure(self.branch, auto_accept_app_orders=True, auto_accept_only_if_paid_online=False,
                  cashier_accept_timeout_minutes=None)
        order = self.order_of(self.place())
        self.assertEqual(order.status, OrderStatus.SENT)
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.ACCEPTED)
        self.assertTrue(order.items.filter(status=OrderItemStatus.FIRED).exists())

    def test_auto_accept_for_paid_online_only_leaves_cash_orders_to_the_cashier(self):
        configure(self.branch, auto_accept_app_orders=True, auto_accept_only_if_paid_online=True)
        order = self.order_of(self.place())
        self.assertEqual(order.status, OrderStatus.PENDING_CASHIER)
        self.assertIsNotNone(order.delivery_info.accept_by)


class CashierTests(AppOrderBase):
    def test_accept_confirms_and_fires_the_kitchen_without_a_waiter(self):
        order = self.order_of(self.place())
        response = self.accept(order)
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.SENT)
        self.assertEqual(order.assigned_cashier_id, self.cashier.pk)
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.ACCEPTED)
        self.assertIsNotNone(order.delivery_info.accepted_at)
        self.assertIsNone(order.delivery_info.accept_by)
        self.assertEqual(self.accept(order).status_code, 409)  # not twice

    def test_a_waiter_or_rider_cannot_accept(self):
        order = self.order_of(self.place())
        for member in (self.waiter, self.rider):
            response = self.as_staff(member).post(f"/api/delivery/orders/{order.pk}/accept/")
            self.assertEqual(response.status_code, 403)

    def test_reject_cancels_voids_the_lines_and_needs_a_reason(self):
        order = self.order_of(self.place())
        board = self.as_staff(self.cashier)
        url = f"/api/delivery/orders/{order.pk}/reject/"
        self.assertEqual(board.post(url, {}, format="json").status_code, 400)
        response = board.post(url, {"reason": "closing early"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.CANCELLED)
        self.assertEqual(order.cancelled_total, Decimal("60.00"))
        self.assertFalse(order.items.exclude(status=OrderItemStatus.VOIDED).exists())
        self.assertIsNone(order.refunded_amount)  # cash: nothing to give back

    def test_the_customer_sees_the_cancelled_order_with_its_reason(self):
        order = self.order_of(self.place())
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/reject/", {"reason": "closing"}, format="json")
        data = self.client.get(f"/api/app/orders/{order.pk}/").data
        self.assertEqual((data["delivery_status"], data["cancel_reason"]), ("cancelled", "closing"))
        self.assertEqual(data["steps"][-1]["key"], "cancelled")
        self.assertEqual(len(data["items"]), 1)  # what was ordered is still shown

    def test_customer_cancel_works_only_before_the_cashier_accepts(self):
        order = self.order_of(self.place())
        self.assertEqual(self.client.post(f"/api/app/orders/{order.pk}/cancel/").status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.cancel_reason, "customer_cancelled")

        accepted = self.order_of(self.place())
        self.accept(accepted)
        response = self.client.post(f"/api/app/orders/{accepted.pk}/cancel/")
        self.assertEqual((response.status_code, response.data["error"]), (409, "error.cancelNotAllowed"))
        self.assertFalse(self.client.get(f"/api/app/orders/{accepted.pk}/").data["can_cancel"])


class OnlinePaymentTests(AppOrderBase):
    def setUp(self):
        super().setUp()
        configure(self.branch, cod_enabled=False, online_payment_enabled=True, online_payment_window_minutes=15)
        for target in ("is_configured",):
            patcher = mock.patch.object(moyasar, target, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(moyasar, "publishable_key", return_value="pk_test_x")
        patcher.start()
        self.addCleanup(patcher.stop)

    def place_online(self, **overrides):
        return self.place(payment_choice="online", **overrides)

    def paid_payload(self, order, payment_id="pay_1", status="paid"):
        order.refresh_from_db()
        bill = Bill.objects.get(pk=order.bill_id)
        return {
            "id": payment_id, "status": status, "amount": billing.to_halalas(billing.amount_outstanding(bill)),
            "currency": "SAR", "source": {"type": "creditcard", "company": "visa"},
            "metadata": {"bill_id": bill.pk, "payment_request_at": bill.pay_requested_at.isoformat()},
        }

    def pay(self, order, payment_id="pay_1", payload=None):
        """Start the payment, then verify it, running the after-commit hooks."""
        self.client.post(f"/api/app/orders/{order.pk}/pay/", {}, format="json")
        payload = payload or self.paid_payload(order, payment_id)
        with mock.patch.object(moyasar, "fetch_payment", return_value=payload), \
                self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"/api/app/orders/{order.pk}/pay/verify/", {"payment_id": payment_id}, format="json")

    def test_an_unpaid_online_order_is_invisible_to_the_cashier(self):
        response = self.place_online()
        self.assertEqual(response.status_code, 201, response.data)
        order = self.order_of(response)
        self.assertEqual((order.status, order.delivery_info.delivery_status), (OrderStatus.OPEN, DeliveryStatus.AWAITING_PAYMENT))
        self.assertTrue(response.data["can_pay"])
        self.assertIsNotNone(response.data["payment_due_by"])
        bill = Bill.objects.get(pk=order.bill_id)
        self.assertIsNone(bill.table_id)
        board = self.as_staff(self.cashier).get("/api/delivery/orders/?status=placed").data
        self.assertEqual(board["results"], [])

    def test_the_payment_amount_is_the_servers_figure_with_the_fee(self):
        order = self.order_of(self.place_online())
        data = self.client.post(f"/api/app/orders/{order.pk}/pay/", {"callback_url": "myapp://paid"}, format="json").data
        self.assertEqual(data["amount_halalas"], 6000)
        self.assertEqual((data["publishable_key"], data["currency"]), ("pk_test_x", "SAR"))
        self.assertEqual(data["metadata"]["bill_id"], order.bill_id)
        self.assertEqual(Bill.objects.get(pk=order.bill_id).status, BillStatus.PAY_REQUESTED)

    def test_a_verified_payment_releases_the_order_to_the_cashier(self):
        order = self.order_of(self.place_online())
        response = self.pay(order)
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertEqual((order.status, order.delivery_info.delivery_status),
                         (OrderStatus.PENDING_CASHIER, DeliveryStatus.PLACED))
        self.assertEqual(Payment.objects.get(order=order).amount, Decimal("60.00"))
        self.assertEqual(MoyasarPayment.objects.get().amount_halalas, 6000)

    def test_an_unpaid_verification_does_not_release_anything(self):
        order = self.order_of(self.place_online())
        response = self.pay(order, payload={**self.paid_payload(order), "status": "failed"})
        self.assertEqual(response.data["result"], "failed")
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.OPEN)

    def test_a_payment_for_another_bill_is_refused(self):
        order = self.order_of(self.place_online())
        payload = self.paid_payload(order)
        payload["metadata"]["bill_id"] = order.bill_id + 99
        response = self.pay(order, payload=payload)
        self.assertEqual((response.status_code, response.data["error"]), (400, "error.paymentVerificationFailed"))

    def test_a_wrong_amount_is_flagged_not_released(self):
        order = self.order_of(self.place_online())
        payload = self.paid_payload(order)
        payload["amount"] -= 100
        self.pay(order, payload=payload)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.OPEN)
        self.assertTrue(MoyasarPayment.objects.get().needs_review)

    def test_auto_accept_for_paid_online_goes_straight_to_the_kitchen_after_payment(self):
        configure(self.branch, cod_enabled=False, online_payment_enabled=True, online_payment_window_minutes=15,
                  auto_accept_app_orders=True, auto_accept_only_if_paid_online=True)
        order = self.order_of(self.place_online())
        self.pay(order)
        order.refresh_from_db()
        self.assertEqual((order.status, order.delivery_info.delivery_status), (OrderStatus.SENT, DeliveryStatus.ACCEPTED))

    # -- refunds -----------------------------------------------------------
    def reject_paid(self):
        order = self.order_of(self.place_online())
        self.pay(order)
        return order

    def test_a_cashier_reject_refunds_the_whole_payment_automatically(self):
        order = self.reject_paid()
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", return_value={"id": "pay_1"}) as refund, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.as_staff(self.cashier).post(
                f"/api/delivery/orders/{order.pk}/reject/", {"reason": "sold out"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        refund.assert_called_once_with("pay_1", 6000)
        row = MoyasarRefund.objects.get()
        self.assertEqual((row.status, row.amount_halalas), (MoyasarRefund.REFUNDED, 6000))
        order.refresh_from_db()
        self.assertEqual(order.refunded_amount, Decimal("60.00"))
        self.assertEqual(Bill.objects.get(pk=order.bill_id).status, BillStatus.CLOSED)
        self.assertEqual(self.client.get(f"/api/app/orders/{order.pk}/").data["refund"], "refunded")

    def test_replaying_the_refund_never_refunds_twice(self):
        order = self.reject_paid()
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", return_value={"id": "r"}) as refund, \
                self.captureOnCommitCallbacks(execute=True):
            self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/reject/", {"reason": "x"}, format="json")
            run_tick()
            run_tick()
        self.assertEqual(refund.call_count, 1)

    def test_a_failed_refund_is_visible_and_retried_by_the_scheduler(self):
        order = self.reject_paid()
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", side_effect=moyasar.MoyasarUnreachable("down")), \
                self.captureOnCommitCallbacks(execute=True):
            self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/reject/", {"reason": "x"}, format="json")
        row = MoyasarRefund.objects.get()
        self.assertEqual((row.status, row.error), (MoyasarRefund.FAILED, "down"))
        self.assertEqual(self.client.get(f"/api/app/orders/{order.pk}/").data["refund"], "failed")
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", return_value={"id": "r"}):
            run_tick()
        row.refresh_from_db()
        self.assertEqual(row.status, MoyasarRefund.REFUNDED)

    def test_an_earlier_refund_whose_answer_was_lost_is_recorded_not_repeated(self):
        order = self.reject_paid()
        payment = MoyasarPayment.objects.get()
        MoyasarRefund.objects.create(payment=payment, amount_halalas=6000, status=MoyasarRefund.PENDING)
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "refunded", "refunded": 6000}), \
                mock.patch.object(moyasar, "refund_payment") as refund:
            run_tick()
        refund.assert_not_called()
        self.assertEqual(MoyasarRefund.objects.get().status, MoyasarRefund.REFUNDED)

    def test_the_customer_cancelling_before_accept_is_refunded_too(self):
        order = self.reject_paid()
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", return_value={"id": "r"}) as refund, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/app/orders/{order.pk}/cancel/")
        self.assertEqual(response.status_code, 200, response.data)
        refund.assert_called_once()

    def test_a_cancelled_order_gets_its_invoice_credit_path_without_a_refund_when_nothing_was_paid(self):
        order = self.order_of(self.place_online())
        with mock.patch.object(moyasar, "refund_payment") as refund, self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/api/app/orders/{order.pk}/cancel/")
        refund.assert_not_called()
        self.assertFalse(MoyasarRefund.objects.exists())


class TickTests(AppOrderBase):
    def test_half_the_time_alerts_the_managers_once_and_the_full_time_cancels(self):
        order = self.order_of(self.place())
        info = order.delivery_info
        now = timezone.now()
        OrderDelivery.objects.filter(pk=info.pk).update(manager_alert_at=now - timedelta(seconds=1))
        with mock.patch("delivery.orders._staff_notify") as notify:
            self.assertEqual(run_tick()["alerted"], 1)
            self.assertEqual(run_tick()["alerted"], 0)
        self.assertEqual(notify.call_args.args[1], "order:accept_overdue")
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PENDING_CASHIER)

        OrderDelivery.objects.filter(pk=info.pk).update(accept_by=now - timedelta(seconds=1))
        self.assertEqual(run_tick()["timed_out"], 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.cancel_reason), (OrderStatus.CANCELLED, "accept_timeout"))
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.CANCELLED)

    def test_an_accepted_order_is_never_timed_out(self):
        order = self.order_of(self.place())
        self.accept(order)
        OrderDelivery.objects.filter(order=order).update(accept_by=timezone.now() - timedelta(hours=1))
        self.assertEqual(run_tick()["timed_out"], 0)

    def test_an_unpaid_online_order_expires_when_its_window_closes(self):
        configure(self.branch, cod_enabled=False, online_payment_enabled=True, online_payment_window_minutes=15)
        with mock.patch.object(moyasar, "is_configured", return_value=True):
            order = self.order_of(self.place(payment_choice="online"))
        OrderDelivery.objects.filter(order=order).update(payment_due_by=timezone.now() - timedelta(seconds=1))
        self.assertEqual(run_tick()["payment_expired"], 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.cancel_reason), (OrderStatus.CANCELLED, "payment_expired"))

    def test_money_that_arrives_after_the_order_was_cancelled_goes_back(self):
        configure(self.branch, cod_enabled=False, online_payment_enabled=True, online_payment_window_minutes=15)
        with mock.patch.object(moyasar, "is_configured", return_value=True):
            order = self.order_of(self.place(payment_choice="online"))
        OrderDelivery.objects.filter(order=order).update(payment_due_by=timezone.now() - timedelta(seconds=1))
        run_tick()
        MoyasarPayment.objects.create(
            bill_id=order.bill_id, payment_id="late_1", status="paid", amount_halalas=6000,
            needs_review=True, review_reason="amount mismatch")
        with mock.patch.object(moyasar, "fetch_payment", return_value={"status": "paid"}), \
                mock.patch.object(moyasar, "refund_payment", return_value={"id": "r"}) as refund:
            self.assertEqual(run_tick()["late_payment_refunds"], 1)
        refund.assert_called_once_with("late_1", 6000)

    def test_the_scheduler_heartbeat_and_overdue_count(self):
        order = self.order_of(self.place())
        board = self.as_staff(self.manager)
        self.assertIsNone(board.get("/api/delivery/scheduler/").data["last_run_at"])
        OrderDelivery.objects.filter(order=order).update(accept_by=timezone.now() - timedelta(minutes=1))
        self.assertEqual(board.get("/api/delivery/scheduler/").data["overdue_orders"], 1)
        run_tick()
        data = board.get("/api/delivery/scheduler/").data
        self.assertIsNotNone(data["last_run_at"])
        self.assertEqual(data["overdue_orders"], 0)


class DeliveryRunTests(AppOrderBase):
    def accepted_and_ready(self):
        order = self.order_of(self.place())
        self.accept(order)
        self.make_ready(order)
        return order

    def test_the_kitchen_moves_the_customers_status(self):
        order = self.order_of(self.place())
        self.accept(order)
        order.items.exclude(status=OrderItemStatus.VOIDED).update(status=OrderItemStatus.PREPARING)
        order.refresh_from_db()
        recompute_order_status_from_items(order, None)
        order.delivery_info.refresh_from_db()
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.PREPARING)
        self.make_ready(order)
        order.delivery_info.refresh_from_db()
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.READY)
        keys = [step["key"] for step in self.client.get(f"/api/app/orders/{order.pk}/").data["steps"]]
        self.assertEqual(keys, ["placed", "accepted", "preparing", "ready", "out_for_delivery", "delivered"])

    def test_assign_pick_up_and_deliver_taking_the_cash(self):
        order = self.accepted_and_ready()
        cashier = self.as_staff(self.cashier)
        self.assertEqual(cashier.post(f"/api/delivery/orders/{order.pk}/assign-rider/",
                                      {"rider": self.rider.pk}, format="json").status_code, 200)
        self.assertEqual(cashier.post(f"/api/delivery/orders/{order.pk}/assign-rider/",
                                      {"rider": self.waiter.pk}, format="json").status_code, 400)

        rider = self.as_staff(self.rider)
        self.assertEqual(rider.post(f"/api/delivery/orders/{order.pk}/delivered/").status_code, 409)  # not out yet
        self.assertEqual(rider.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/app/orders/{order.pk}/").data["rider"], {"name": "Rider"})

        response = rider.post(f"/api/delivery/orders/{order.pk}/delivered/", {"cash_tendered": "100.00"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), (OrderStatus.PAID, PaymentStatus.PAID))
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.DELIVERED)
        payment = Payment.objects.get(order=order)
        self.assertEqual((payment.amount, payment.cash_tendered, payment.change_given),
                         (Decimal("60.00"), Decimal("100.00"), Decimal("40.00")))

    def test_short_cash_is_refused_and_nothing_is_recorded(self):
        order = self.accepted_and_ready()
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/assign-rider/", {"rider": self.rider.pk}, format="json")
        rider = self.as_staff(self.rider)
        rider.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/")
        response = rider.post(f"/api/delivery/orders/{order.pk}/delivered/", {"cash_tendered": "10"}, format="json")
        self.assertEqual((response.status_code, response.data["error"]), (409, "error.cashShort"))
        self.assertFalse(Payment.objects.exists())
        order.delivery_info.refresh_from_db()
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.OUT_FOR_DELIVERY)

    def test_a_rider_only_sees_and_acts_on_their_own_orders(self):
        order = self.accepted_and_ready()
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/assign-rider/", {"rider": self.rider.pk}, format="json")
        mine, theirs = self.as_staff(self.rider), self.as_staff(self.other_rider)
        self.assertEqual(len(mine.get("/api/delivery/orders/").data["results"]), 1)
        self.assertEqual(theirs.get("/api/delivery/orders/").data["results"], [])
        self.assertEqual(theirs.get(f"/api/delivery/orders/{order.pk}/").status_code, 404)
        self.assertEqual(theirs.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/").status_code, 403)

    def test_a_rider_can_pick_up_an_unassigned_order_for_themselves(self):
        order = self.accepted_and_ready()
        response = self.as_staff(self.rider).post(f"/api/delivery/orders/{order.pk}/out-for-delivery/")
        self.assertEqual(response.status_code, 200, response.data)
        order.delivery_info.refresh_from_db()
        self.assertEqual(order.delivery_info.rider_id, self.rider.pk)

    def test_a_failed_delivery_needs_a_reason_and_alerts_the_managers(self):
        order = self.accepted_and_ready()
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/assign-rider/", {"rider": self.rider.pk}, format="json")
        rider = self.as_staff(self.rider)
        rider.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/")
        self.assertEqual(rider.post(f"/api/delivery/orders/{order.pk}/failed/", {}, format="json").status_code, 400)
        with mock.patch("delivery.orders._staff_notify") as notify:
            response = rider.post(f"/api/delivery/orders/{order.pk}/failed/", {"reason": "no answer"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(notify.call_args.args[1], "order:delivery_failed")
        order.delivery_info.refresh_from_db()
        self.assertEqual((order.delivery_info.delivery_status, order.delivery_info.failure_reason), ("failed", "no answer"))

    def test_pickup_is_collected_at_the_counter_with_cash(self):
        configure(self.branch, pickup_enabled=True)
        from .tests import open_every_day
        open_every_day(self.branch, "restaurant")
        order = self.order_of(self.place(fulfillment="pickup"))
        self.accept(order)
        self.make_ready(order)
        order.delivery_info.refresh_from_db()
        self.assertEqual(order.delivery_info.delivery_status, DeliveryStatus.READY_FOR_PICKUP)
        response = self.as_staff(self.cashier).post(
            f"/api/delivery/orders/{order.pk}/collected/", {"cash_tendered": "50"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.delivery_info.delivery_status), (OrderStatus.PAID, "collected"))
        self.assertEqual(Payment.objects.get(order=order).amount, Decimal("50.00"))

    def test_the_riders_list_and_board_filters(self):
        listing = self.as_staff(self.cashier).get("/api/delivery/riders/").data
        self.assertEqual(sorted(row["name"] for row in listing), ["Rider", "Rider2"])
        self.place()
        board = self.as_staff(self.cashier)
        self.assertEqual(len(board.get("/api/delivery/orders/?active=1").data["results"]), 1)
        self.assertEqual(board.get("/api/delivery/orders/?status=delivered").data["results"], [])
        row = board.get("/api/delivery/orders/").data["results"][0]
        self.assertEqual(row["customer"], {"name": "Ali", "phone": "0501234567"})
        self.assertFalse(row["is_overdue"])
        self.assertEqual(self.as_staff(self.waiter).get("/api/delivery/orders/").status_code, 403)


class ReviewAndPushTests(AppOrderBase):
    def delivered_order(self):
        order = self.order_of(self.place())
        self.accept(order)
        self.make_ready(order)
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/assign-rider/", {"rider": self.rider.pk}, format="json")
        rider = self.as_staff(self.rider)
        rider.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/")
        rider.post(f"/api/delivery/orders/{order.pk}/delivered/", {"cash_tendered": "100"}, format="json")
        return order

    def test_a_delivered_order_can_be_reviewed_once_and_waits_for_approval(self):
        order = self.delivered_order()
        url = f"/api/app/orders/{order.pk}/review/"
        self.assertTrue(self.client.get(f"/api/app/orders/{order.pk}/").data["can_review"])
        response = self.client.post(url, {"rating": 4, "delivery_rating": 5, "comment": "Hot and fast"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["review"]["status"], "pending")
        self.assertFalse(response.data["can_review"])
        again = self.client.post(url, {"rating": 5}, format="json")
        self.assertEqual((again.status_code, again.data["error"]), (409, "error.alreadyReviewed"))
        self.assertEqual(APIClient().get("/api/reviews/public/").data["reviews"], [])  # not published yet

    def test_an_undelivered_order_cannot_be_reviewed(self):
        order = self.order_of(self.place())
        response = self.client.post(f"/api/app/orders/{order.pk}/review/", {"rating": 5}, format="json")
        self.assertEqual((response.status_code, response.data["error"]), (409, "error.reviewNotAllowedYet"))

    def test_the_owner_reply_shows_to_the_customer_and_on_the_public_list(self):
        order = self.delivered_order()
        self.client.post(f"/api/app/orders/{order.pk}/review/", {"rating": 5, "comment": "Great"}, format="json")
        from reviews.models import Review
        review = Review.objects.get(order=order)
        manager = self.as_staff(self.manager)
        self.assertEqual(manager.post(f"/api/reviews/{review.pk}/approve/").status_code, 200)
        response = manager.post(f"/api/reviews/{review.pk}/reply/", {"reply": "Thank you!"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["owner_reply"], "Thank you!")
        self.assertEqual(self.client.get(f"/api/app/orders/{order.pk}/").data["review"]["owner_reply"], "Thank you!")
        public = APIClient().get("/api/reviews/public/").data["reviews"]
        self.assertEqual(public[0]["owner_reply"], "Thank you!")
        self.assertEqual(manager.post(f"/api/reviews/{review.pk}/reply/", {"reply": ""}, format="json").data["owner_reply"], "")
        self.assertEqual(self.as_staff(self.waiter).post(f"/api/reviews/{review.pk}/reply/", {"reply": "x"}, format="json").status_code, 403)

    def test_devices_register_move_and_unregister(self):
        from notifications.models import DeviceToken
        url = "/api/app/devices/"
        self.assertEqual(self.client.post(url, {"token": "ExponentPushToken[abc]", "platform": "ios"}, format="json").status_code, 204)
        self.assertEqual(DeviceToken.objects.get().account_id, self.account.pk)
        other = self.customer(self.make_account("0509999999", "Sara"))
        other.post(url, {"token": "ExponentPushToken[abc]"}, format="json")  # the phone changed hands
        self.assertEqual(DeviceToken.objects.get().account.name, "Sara")
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)
        other.delete(url, {"token": "ExponentPushToken[abc]"}, format="json")
        self.assertFalse(DeviceToken.objects.exists())

    def test_a_status_change_pushes_once_and_a_failure_never_breaks_the_order(self):
        from notifications.models import DeviceToken
        DeviceToken.objects.create(account=self.account, token="ExponentPushToken[abc]")
        order = self.order_of(self.place())
        with mock.patch("notifications.push.requests.post") as post, self.captureOnCommitCallbacks(execute=True):
            post.return_value.json.return_value = {"data": [{"status": "ok"}]}
            self.accept(order)
        messages = post.call_args.kwargs["json"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["to"], "ExponentPushToken[abc]")
        self.assertEqual(messages[0]["data"]["delivery_status"], "accepted")
        self.assertEqual(post.call_count, 1)  # accept + sync did not both send it

        with mock.patch("notifications.push.requests.post", side_effect=RuntimeError("down")), \
                self.captureOnCommitCallbacks(execute=True):
            self.make_ready(order)
        order.refresh_from_db()
        self.assertEqual(order.delivery_info.delivery_status, "ready")

    def test_an_unregistered_device_is_dropped_when_expo_says_so(self):
        from notifications.models import DeviceToken
        DeviceToken.objects.create(account=self.account, token="ExponentPushToken[gone]")
        order = self.order_of(self.place())
        with mock.patch("notifications.push.requests.post") as post, self.captureOnCommitCallbacks(execute=True):
            post.return_value.json.return_value = {"data": [{"status": "error", "details": {"error": "DeviceNotRegistered"}}]}
            self.accept(order)
        self.assertFalse(DeviceToken.objects.exists())


class FollowUpTests(AppOrderBase):
    """Review requests, the low-rating alert, blocking and the report — each off until the owner sets it."""

    def delivered_order(self):
        order = self.order_of(self.place())
        self.accept(order)
        self.make_ready(order)
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{order.pk}/assign-rider/", {"rider": self.rider.pk}, format="json")
        rider = self.as_staff(self.rider)
        rider.post(f"/api/delivery/orders/{order.pk}/out-for-delivery/")
        rider.post(f"/api/delivery/orders/{order.pk}/delivered/", {"cash_tendered": "100"}, format="json")
        return order

    def test_both_follow_ups_are_off_and_listed_until_the_owner_sets_a_number(self):
        data = self.as_staff(self.manager).get("/api/delivery/settings/").data
        self.assertEqual(sorted(data["optional_off"]), ["low_rating_threshold", "review_request_delay_minutes"])
        configure(self.branch, review_request_delay_minutes=30, low_rating_threshold=2)
        self.assertEqual(self.as_staff(self.manager).get("/api/delivery/settings/").data["optional_off"], [])

    def test_a_review_request_goes_out_once_after_the_owners_delay(self):
        order = self.delivered_order()
        OrderDelivery.objects.filter(order=order).update(delivered_at=timezone.now() - timedelta(minutes=31))
        with mock.patch("notifications.push.push_review_request") as push:
            self.assertEqual(run_tick()["review_requests"], 0)  # no delay set: nothing is sent
            push.assert_not_called()
            configure(self.branch, review_request_delay_minutes=30)
            self.assertEqual(run_tick()["review_requests"], 1)
            self.assertEqual(run_tick()["review_requests"], 0)  # asked once
            push.assert_called_once()

    def test_no_review_request_before_the_delay_or_after_the_customer_already_reviewed(self):
        configure(self.branch, review_request_delay_minutes=30)
        order = self.delivered_order()
        with mock.patch("notifications.push.push_review_request") as push:
            self.assertEqual(run_tick()["review_requests"], 0)  # delivered just now
            OrderDelivery.objects.filter(order=order).update(delivered_at=timezone.now() - timedelta(minutes=31))
            self.client.post(f"/api/app/orders/{order.pk}/review/", {"rating": 5}, format="json")
            self.assertEqual(run_tick()["review_requests"], 0)
            push.assert_not_called()

    def test_a_low_rating_alerts_the_managers_only_when_the_owner_set_a_threshold(self):
        order = self.delivered_order()
        url = f"/api/app/orders/{order.pk}/review/"
        with mock.patch("delivery.orders._staff_notify") as notify:
            self.assertEqual(self.client.post(url, {"rating": 1}, format="json").status_code, 201)
            notify.assert_not_called()  # threshold empty
        second = self.delivered_order()
        configure(self.branch, low_rating_threshold=2)
        with mock.patch("delivery.orders._staff_notify") as notify:
            self.client.post(f"/api/app/orders/{second.pk}/review/", {"rating": 2}, format="json")
            self.assertEqual(notify.call_args.args[1], "review:low_rating")
        third = self.delivered_order()
        with mock.patch("delivery.orders._staff_notify") as notify:
            self.client.post(f"/api/app/orders/{third.pk}/review/", {"rating": 3}, format="json")
            notify.assert_not_called()

    def test_a_blocked_account_cannot_order_but_can_still_browse(self):
        self.account.is_blocked = True
        self.account.save()
        response = self.place()
        self.assertEqual((response.status_code, response.data["error"]), (403, "error.accountBlocked"))
        self.assertFalse(Order.objects.exists())
        self.assertEqual(self.client.get("/api/app/me/").status_code, 200)

    def test_the_report_counts_what_happened_and_judges_lateness_by_each_orders_own_promise(self):
        order = self.delivered_order()
        info = order.delivery_info
        OrderDelivery.objects.filter(pk=info.pk).update(delivered_at=info.placed_at + timedelta(minutes=info.eta_minutes - 1))
        cancelled = self.order_of(self.place())
        self.as_staff(self.cashier).post(f"/api/delivery/orders/{cancelled.pk}/reject/", {"reason": "closing"}, format="json")
        data = self.as_staff(self.manager).get("/api/delivery/reports/?preset=today").data
        self.assertEqual((data["orders"]["total"], data["orders"]["completed"], data["orders"]["cancelled"]), (2, 1, 1))
        self.assertEqual(data["sales"], Decimal("50.00"))
        self.assertEqual(data["delivery_fees"], Decimal("10.00"))
        self.assertEqual(data["on_time"], {"count": 1, "of": 1, "percent": 100.0})
        self.assertEqual(data["cancel_reasons"], {"closing": 1})
        self.assertEqual(data["riders"][0]["delivered"], 1)
        self.assertEqual(self.as_staff(self.waiter).get("/api/delivery/reports/").status_code, 403)

    def test_a_late_delivery_is_not_on_time(self):
        order = self.delivered_order()
        info = order.delivery_info
        OrderDelivery.objects.filter(pk=info.pk).update(delivered_at=info.placed_at + timedelta(minutes=info.eta_minutes + 5))
        data = self.as_staff(self.manager).get("/api/delivery/reports/?preset=today").data
        self.assertEqual(data["on_time"], {"count": 0, "of": 1, "percent": 0.0})
