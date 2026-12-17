"""
The customer mobile app's accounts (docs/mobile-app-plan.md §6.1): ordering
without a sign-up screen, no phone-merging while a phone is unverified,
fail-closed OTP and throttling, and tokens that never cross with staff tokens.
"""

from datetime import timedelta
from unittest import mock

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import Staff, StaffRole
from branches.models import Branch
from common.throttling import FailClosedScopedRateThrottle
from delivery.models import DeliverySettings

from .app_auth import issue_tokens
from .models import Customer, CustomerAccount, CustomerAddress, MarketingConsent, PhoneOtp
from .otp import OtpDeliveryFailed
from .services import customer_for_account, delete_account, find_or_create_customer

ALL_RATES = {
    "app-register": "1000/min", "app-refresh": "1000/min",
    "app-otp-request": "1000/min", "app-otp-verify": "1000/min",
}
# Test values typed in by the test, as an operator would put them in .env.
OTP_ENV = dict(
    OTP_CODE_TTL_SECONDS=300, OTP_MAX_VERIFY_ATTEMPTS=3, OTP_MAX_SENDS=3, OTP_SEND_WINDOW_SECONDS=600,
    WHATSAPP_PHONE_NUMBER_ID="1", WHATSAPP_ACCESS_TOKEN="t",
    WHATSAPP_OTP_TEMPLATE_NAME="otp", WHATSAPP_OTP_TEMPLATE_LANGUAGE="en",
)


def make_account(phone="0501234567", verified=False, **fields):
    from .services import phone_key

    return CustomerAccount.objects.create(
        phone=phone, phone_key=phone_key(phone), name=fields.pop("name", "Ali"),
        phone_verified_at=timezone.now() if verified else None, **fields,
    )


class _AppTestCase(TestCase):
    verification_mode = "none"

    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        if self.verification_mode is not None:
            DeliverySettings.objects.create(branch=self.branch, verification_mode=self.verification_mode)
        patcher = mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, ALL_RATES)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = APIClient()

    def bearer(self, token):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def signed_in(self, account):
        return self.bearer(issue_tokens(account)["access"])


class RegisterTests(_AppTestCase):
    url = "/api/app/auth/register/"

    def post(self, **payload):
        return self.client.post(self.url, {"name": "Ali", "phone": "0501234567", **payload}, format="json")

    def test_ordering_needs_no_sign_up_screen_just_name_and_phone(self):
        response = self.post()
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.data["account"]["phone_verified"])
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        account = CustomerAccount.objects.get()
        self.assertEqual(account.phone_key, "501234567")
        self.assertIsNone(account.phone_verified_at)

    def test_an_unverified_phone_is_not_unique(self):
        self.assertEqual(self.post().status_code, 201)
        self.assertEqual(self.post().status_code, 201)
        self.assertEqual(CustomerAccount.objects.count(), 2)

    def test_marketing_consent_is_only_what_the_customer_chose(self):
        self.post()
        self.assertEqual(CustomerAccount.objects.get().marketing_consent, MarketingConsent.UNKNOWN)
        self.post(marketing_consent="opted_in")
        chosen = CustomerAccount.objects.latest("id")
        self.assertEqual(chosen.marketing_consent, MarketingConsent.OPTED_IN)
        self.assertIsNotNone(chosen.consent_changed_at)
        self.assertEqual(self.post(marketing_consent="unknown").status_code, 400)

    def test_bad_input_is_rejected(self):
        self.assertEqual(self.post(phone="12").data["phone"], ["error.phoneInvalid"])
        self.assertEqual(self.client.post(self.url, {"phone": "0501234567"}, format="json").status_code, 400)

    def test_it_refuses_while_the_owner_has_not_chosen_a_verification_mode(self):
        DeliverySettings.objects.filter(branch=self.branch).update(verification_mode="")
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "error.verificationNotConfigured"})
        self.assertFalse(CustomerAccount.objects.exists())

    def test_verification_on_means_register_is_not_the_way_in(self):
        DeliverySettings.objects.filter(branch=self.branch).update(verification_mode="whatsapp")
        response = self.post()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {"error": "error.verificationRequired"})

    def test_it_refuses_while_its_rate_is_unset(self):
        with mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, {"app-register": ""}):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "error.throttleNotConfigured"})
        self.assertFalse(CustomerAccount.objects.exists())


class NoSettingsRowTests(_AppTestCase):
    verification_mode = None

    def test_a_branch_with_no_delivery_settings_refuses_too(self):
        response = self.client.post("/api/app/auth/register/", {"name": "A", "phone": "0501234567"}, format="json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "error.verificationNotConfigured"})


class TokenTests(_AppTestCase):
    def register(self):
        return self.client.post(
            "/api/app/auth/register/", {"name": "Ali", "phone": "0501234567"}, format="json").data

    def test_the_access_token_opens_the_profile(self):
        session = self.register()
        response = self.bearer(session["access"]).get("/api/app/me/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "Ali")

    def test_no_token_means_signed_out(self):
        self.assertEqual(self.client.get("/api/app/me/").status_code, 401)

    def test_a_staff_token_never_opens_customer_endpoints_and_vice_versa(self):
        staff = Staff.objects.create(branch=self.branch, name="M", role=StaffRole.MANAGER, password_hash="x")
        staff_token = AccessToken()
        staff_token["staff_id"] = staff.pk
        self.assertEqual(self.bearer(str(staff_token)).get("/api/app/me/").status_code, 401)

        customer = self.register()["access"]
        self.assertEqual(self.bearer(customer).get("/api/branches/active/").status_code, 401)

    def test_refresh_gives_a_new_pair_and_rejects_an_access_token(self):
        session = self.register()
        response = self.client.post("/api/app/auth/refresh/", {"refresh": session["refresh"]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.bearer(response.data["access"]).get("/api/app/me/").status_code, 200)
        wrong = self.client.post("/api/app/auth/refresh/", {"refresh": session["access"]}, format="json")
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(self.client.post("/api/app/auth/refresh/", {}, format="json").status_code, 401)

    def test_refresh_refuses_while_its_rate_is_unset(self):
        session = self.register()
        with mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, {"app-refresh": ""}):
            response = self.client.post("/api/app/auth/refresh/", {"refresh": session["refresh"]}, format="json")
        self.assertEqual(response.status_code, 503)

    def test_a_deleted_account_can_no_longer_sign_in_or_refresh(self):
        session = self.register()
        client = self.bearer(session["access"])
        self.assertEqual(client.delete("/api/app/me/").status_code, 204)
        self.assertEqual(client.get("/api/app/me/").status_code, 401)
        again = self.client.post("/api/app/auth/refresh/", {"refresh": session["refresh"]}, format="json")
        self.assertEqual(again.status_code, 401)

    def test_profile_can_be_updated(self):
        client = self.bearer(self.register()["access"])
        response = client.patch(
            "/api/app/me/", {"name": "Omar", "language": "ar", "marketing_consent": "opted_out"}, format="json")
        self.assertEqual(response.status_code, 200)
        account = CustomerAccount.objects.get()
        self.assertEqual((account.name, account.language, account.marketing_consent), ("Omar", "ar", "opted_out"))


class AddressTests(_AppTestCase):
    payload = {"label": "Home", "latitude": "24.7136", "longitude": "46.6753", "address_line": "Street 1"}

    def setUp(self):
        super().setUp()
        self.ali = make_account(name="Ali")
        self.sara = make_account(phone="0509999999", name="Sara")

    def test_addresses_belong_to_one_account(self):
        ali, sara = self.signed_in(self.ali), self.signed_in(self.sara)
        created = ali.post("/api/app/addresses/", self.payload, format="json")
        self.assertEqual(created.status_code, 201)
        self.assertEqual(len(ali.get("/api/app/addresses/").data), 1)
        self.assertEqual(sara.get("/api/app/addresses/").data, [])
        self.assertEqual(sara.get(f"/api/app/addresses/{created.data['id']}/").status_code, 404)
        self.assertEqual(sara.delete(f"/api/app/addresses/{created.data['id']}/").status_code, 404)

    def test_only_one_address_is_the_default(self):
        client = self.signed_in(self.ali)
        first = client.post("/api/app/addresses/", {**self.payload, "is_default": True}, format="json").data
        second = client.post("/api/app/addresses/", {**self.payload, "is_default": True}, format="json").data
        defaults = CustomerAddress.objects.filter(account=self.ali, is_default=True)
        self.assertEqual([a.pk for a in defaults], [second["id"]])
        self.assertNotEqual(first["id"], second["id"])

    def test_coordinates_are_validated(self):
        client = self.signed_in(self.ali)
        response = client.post("/api/app/addresses/", {**self.payload, "latitude": "95"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_signed_out_is_refused(self):
        self.assertEqual(self.client.get("/api/app/addresses/").status_code, 401)


class CustomerLinkingTests(TestCase):
    """§6.1: no merging by phone while the phone is unverified."""

    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")

    def test_unverified_accounts_get_their_own_rows_and_never_the_pos_customer(self):
        pos, _ = find_or_create_customer(self.branch, "0501234567", "At the till")
        first = customer_for_account(self.branch, make_account(name="One"))
        second = customer_for_account(self.branch, make_account(name="Two"))
        self.assertEqual(len({pos.pk, first.pk, second.pk}), 3)
        self.assertEqual(first.account.name, "One")
        # asking again gives the same row, not a new one
        self.assertEqual(customer_for_account(self.branch, first.account).pk, first.pk)

    def test_the_pos_and_qr_lookup_by_phone_ignores_app_rows(self):
        app_row = customer_for_account(self.branch, make_account())
        found, created = find_or_create_customer(self.branch, "+966 50 123 4567", "Walk-in")
        self.assertTrue(created)
        self.assertNotEqual(found.pk, app_row.pk)
        self.assertIsNone(found.account_id)
        again, created_again = find_or_create_customer(self.branch, "0501234567")
        self.assertEqual((again.pk, created_again), (found.pk, False))

    def test_a_verified_account_links_to_the_existing_pos_customer(self):
        pos, _ = find_or_create_customer(self.branch, "0501234567", "At the till")
        account = make_account(verified=True)
        linked = customer_for_account(self.branch, account)
        self.assertEqual(linked.pk, pos.pk)
        self.assertEqual(linked.account_id, account.pk)

    def test_the_accounts_consent_fills_an_unasked_row_but_never_overrides_one(self):
        opted_in = make_account(marketing_consent=MarketingConsent.OPTED_IN, consent_changed_at=timezone.now())
        self.assertEqual(customer_for_account(self.branch, opted_in).marketing_consent, MarketingConsent.OPTED_IN)

        pos, _ = find_or_create_customer(self.branch, "0507777777", "Till")
        pos.marketing_consent = MarketingConsent.OPTED_OUT
        pos.save()
        verified = make_account(
            phone="0507777777", verified=True,
            marketing_consent=MarketingConsent.OPTED_IN, consent_changed_at=timezone.now())
        self.assertEqual(customer_for_account(self.branch, verified).marketing_consent, MarketingConsent.OPTED_OUT)

    def test_deleting_an_account_removes_personal_data_but_keeps_the_row_for_accounting(self):
        account = make_account(marketing_consent=MarketingConsent.OPTED_IN)
        row = customer_for_account(self.branch, account)
        CustomerAddress.objects.create(
            account=account, latitude="24.7", longitude="46.6", address_line="Street 1")
        delete_account(account)
        row.refresh_from_db()
        account = CustomerAccount.all_objects.get(pk=account.pk)
        self.assertIsNone(row.account_id)
        self.assertEqual((row.name, row.marketing_consent), ("", MarketingConsent.OPTED_OUT))
        self.assertTrue(row.phone.startswith("deleted-"))
        self.assertEqual((account.name, account.phone, account.phone_key), ("", "", ""))
        self.assertTrue(account.is_deleted)
        self.assertFalse(CustomerAddress.all_objects.filter(account=account).exists())

    def test_only_verified_phones_are_unique(self):
        make_account(verified=False)
        make_account(verified=False)  # allowed: nothing proves who typed it
        first = make_account(verified=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_account(verified=True)
        # a deleted account gives its number back
        delete_account(first)
        self.assertTrue(make_account(verified=True).pk)

    def test_the_old_pos_rule_still_holds_for_rows_without_an_account(self):
        Customer.objects.create(branch=self.branch, phone="0501234567")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Customer.objects.create(branch=self.branch, phone="0501234567")


class _FakeSender:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, phone, code):
        if self.fail:
            raise OtpDeliveryFailed("down")
        self.sent.append((phone, code))


class OtpTests(_AppTestCase):
    verification_mode = "whatsapp"

    def setUp(self):
        super().setUp()
        self.sender = _FakeSender()
        patcher = mock.patch("customers.otp.sender_for", return_value=self.sender)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = self.settings(**OTP_ENV)
        settings.enable()
        self.addCleanup(settings.disable)

    def request(self, phone="0501234567"):
        return self.client.post("/api/app/auth/otp/request/", {"phone": phone}, format="json")

    def verify(self, code, client=None, **extra):
        return (client or self.client).post(
            "/api/app/auth/otp/verify/", {"phone": "0501234567", "code": code, **extra}, format="json")

    def last_code(self):
        return self.sender.sent[-1][1]

    def test_a_correct_code_creates_a_verified_account(self):
        self.assertEqual(self.request().status_code, 204)
        response = self.verify(self.last_code(), name="Ali")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["account"]["phone_verified"])
        self.assertEqual(CustomerAccount.objects.get().name, "Ali")
        self.assertEqual(self.verify(self.last_code()).data, {"error": "error.otpInvalid"})  # single use

    def test_only_a_hash_of_the_code_is_stored(self):
        self.request()
        self.assertNotIn(self.last_code(), PhoneOtp.objects.get().code_hash)

    def test_a_wrong_code_is_refused_and_too_many_wrong_codes_lock_the_code(self):
        self.request()
        for _ in range(3):
            self.assertEqual(self.verify("000000" if self.last_code() != "000000" else "111111").status_code, 400)
        locked = self.verify(self.last_code())
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(locked.data, {"error": "error.otpTooManyAttempts"})

    def test_an_expired_code_is_refused(self):
        self.request()
        PhoneOtp.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.verify(self.last_code()).data, {"error": "error.otpInvalid"})

    def test_sending_is_limited_per_phone(self):
        for _ in range(3):
            self.assertEqual(self.request().status_code, 204)
        limited = self.request()
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.data, {"error": "error.otpSendLimit"})
        self.assertEqual(self.request("0509999999").status_code, 204)  # another phone is unaffected

    def test_a_failed_send_is_reported_and_its_code_is_unusable(self):
        self.sender.fail = True
        response = self.request()
        self.assertEqual((response.status_code, response.data), (502, {"error": "error.otpDeliveryFailed"}))
        self.assertIsNotNone(PhoneOtp.objects.get().consumed_at)

    def test_a_verified_phone_signs_the_same_account_in_on_a_new_phone(self):
        self.request()
        first = self.verify(self.last_code(), name="Ali")
        self.request()
        second = self.verify(self.last_code(), client=APIClient())
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data["account"]["id"], first.data["account"]["id"])
        self.assertEqual(CustomerAccount.objects.count(), 1)

    def test_an_unverified_account_becomes_the_verified_one_when_it_proves_its_phone(self):
        unverified = make_account(name="Ali")
        self.request()
        response = self.verify(self.last_code(), client=self.signed_in(unverified))
        self.assertEqual(response.status_code, 200)
        unverified.refresh_from_db()
        self.assertIsNotNone(unverified.phone_verified_at)
        self.assertEqual(response.data["account"]["id"], unverified.pk)
        self.assertEqual(unverified.name, "Ali")

    def test_register_is_closed_while_verification_is_on(self):
        response = self.client.post("/api/app/auth/register/", {"name": "A", "phone": "0501234567"}, format="json")
        self.assertEqual(response.status_code, 409)

    def test_otp_is_refused_while_any_required_setting_is_empty(self):
        for name in ("OTP_CODE_TTL_SECONDS", "OTP_MAX_VERIFY_ATTEMPTS", "OTP_MAX_SENDS", "OTP_SEND_WINDOW_SECONDS",
                     "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_OTP_TEMPLATE_NAME"):
            with self.subTest(setting=name), self.settings(**{name: 0 if name.startswith("OTP_") else ""}):
                response = self.request()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.data, {"error": "error.otpNotConfigured"})
                self.assertEqual(self.verify("123456").status_code, 503)
        self.assertEqual(self.sender.sent, [])
        self.assertFalse(PhoneOtp.objects.exists())

    def test_sms_has_no_provider_so_it_is_refused(self):
        DeliverySettings.objects.filter(branch=self.branch).update(verification_mode="sms")
        response = self.request()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "error.otpNotConfigured"})

    def test_otp_endpoints_refuse_while_their_rates_are_unset(self):
        rates = {"app-otp-request": "", "app-otp-verify": ""}
        with mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, rates):
            self.assertEqual(self.request().data, {"error": "error.throttleNotConfigured"})
            self.assertEqual(self.verify("123456").data, {"error": "error.throttleNotConfigured"})

    def test_otp_is_not_available_when_verification_is_off(self):
        DeliverySettings.objects.filter(branch=self.branch).update(verification_mode="none")
        self.assertEqual(self.request().data, {"error": "error.verificationNotEnabled"})


class MarketingAudienceTests(TestCase):
    """§6.1: marketing only to verified numbers; an opt-out on any row wins."""

    def setUp(self):
        from marketing.models import AudienceConsent
        from marketing.services import audience_queryset, sendable_customers

        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.audience = lambda: sendable_customers(audience_queryset(
            self.branch, consent=AudienceConsent.OPTED_IN, min_orders=0,
            ordered_within_days=0, not_ordered_for_days=0))

    def opted_in(self, **fields):
        return make_account(marketing_consent=MarketingConsent.OPTED_IN, consent_changed_at=timezone.now(), **fields)

    def test_an_unverified_app_account_is_never_in_the_audience_even_if_it_opted_in(self):
        customer_for_account(self.branch, self.opted_in())
        self.assertEqual(self.audience(), [])

    def test_a_verified_app_account_that_opted_in_is_reachable(self):
        row = customer_for_account(self.branch, self.opted_in(verified=True))
        self.assertEqual([c.pk for c in self.audience()], [row.pk])

    def test_pos_customers_keep_the_existing_consent_rules(self):
        pos, _ = find_or_create_customer(self.branch, "0501234567", "Till")
        pos.marketing_consent = MarketingConsent.OPTED_IN
        pos.save()
        self.assertEqual([c.pk for c in self.audience()], [pos.pk])

    def test_an_opt_out_on_a_duplicate_row_blocks_the_number(self):
        pos, _ = find_or_create_customer(self.branch, "0501234567", "Till")
        pos.marketing_consent = MarketingConsent.OPTED_IN
        pos.save()
        declined = make_account(marketing_consent=MarketingConsent.OPTED_OUT, consent_changed_at=timezone.now())
        customer_for_account(self.branch, declined)
        self.assertEqual(self.audience(), [])
