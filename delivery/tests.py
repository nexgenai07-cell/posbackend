"""
Delivery configuration and the serviceability check.

Every number below is a TEST value typed into the settings by the test, the
same way an owner would type it in the admin. None of them is a default in the
code (docs/mobile-app-plan.md §4A "Configuration rule").
"""

import math
from datetime import datetime, time, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Staff, StaffRole
from branches.models import Branch
from common.throttling import FailClosedScopedRateThrottle

from .models import (
    DeliveryArea,
    DistanceTier,
    HoursScope,
    OpeningInterval,
    PeakSurcharge,
)
from .services import (
    check_serviceable,
    delivery_missing,
    get_settings,
    is_open,
    pickup_missing,
)

# Wednesday 16 December 2026, 12:00 UTC. The branch below is in UTC.
NOON = datetime(2026, 12, 16, 12, 0, tzinfo=dt_timezone.utc)
# 0.036 degrees of latitude is about 4.0 km; 0.054 is about 6.0 km.
BRANCH_LAT, BRANCH_LNG = Decimal("24.713600"), Decimal("46.675300")
NEAR = (24.7136 + 0.036, 46.6753)
FAR = (24.7136 + 0.054, 46.6753)


def open_every_day(branch, scope=HoursScope.DELIVERY):
    for weekday in range(7):
        OpeningInterval.objects.create(
            branch=branch, scope=scope, weekday=weekday, opens_at=time(0, 0), closes_at=time.max,
        )


def configure(branch, **overrides):
    """A fully configured branch, as an owner would leave it."""
    branch.latitude, branch.longitude, branch.timezone = BRANCH_LAT, BRANCH_LNG, "UTC"
    branch.save()
    settings = get_settings(branch)
    values = dict(
        delivery_enabled=True, coverage_mode="radius", radius_km=Decimal("5"),
        fee_mode="flat", flat_fee=Decimal("10"), delivery_fee_vat_category="S",
        min_order_amount=Decimal("30"), est_prep_minutes=20, est_minutes_per_km=Decimal("3"),
        cod_enabled=True, cod_max_amount=Decimal("200"), cod_max_amount_first_order=Decimal("100"),
        online_payment_enabled=False, auto_accept_app_orders=False, cashier_accept_timeout_minutes=10,
        verification_mode="none",
    )
    values.update(overrides)
    for name, value in values.items():
        setattr(settings, name, value)
    settings.save()
    if not branch.opening_intervals.filter(scope=HoursScope.DELIVERY).exists():
        open_every_day(branch)
    return settings


class SetupChecklistTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")

    def test_an_untouched_branch_reports_everything_missing_and_has_no_defaults(self):
        settings = get_settings(self.branch)
        self.assertFalse(settings.delivery_enabled)
        self.assertFalse(settings.pickup_enabled)
        for name in ("radius_km", "flat_fee", "min_order_amount", "cod_max_amount", "est_prep_minutes",
                     "cashier_accept_timeout_minutes", "cod_enabled", "auto_accept_app_orders"):
            self.assertIsNone(getattr(settings, name), name)
        self.assertEqual(settings.verification_mode, "")
        missing = delivery_missing(settings, self.branch)
        for name in ("verification_mode", "coverage_mode", "fee_mode", "min_order_amount",
                     "branch_location", "delivery_hours", "auto_accept_app_orders", "cod_enabled"):
            self.assertIn(name, missing)

    def test_a_complete_setup_has_nothing_missing(self):
        settings = configure(self.branch)
        self.assertEqual(delivery_missing(settings, self.branch), [])

    def test_cod_without_its_limits_is_incomplete(self):
        settings = configure(self.branch, cod_max_amount=None, cod_max_amount_first_order=None)
        missing = delivery_missing(settings, self.branch)
        self.assertIn("cod_max_amount", missing)
        self.assertIn("cod_max_amount_first_order", missing)

    def test_auto_accept_off_needs_a_timeout_and_on_needs_the_paid_online_choice(self):
        settings = configure(self.branch, cashier_accept_timeout_minutes=None)
        self.assertIn("cashier_accept_timeout_minutes", delivery_missing(settings, self.branch))
        settings = configure(self.branch, auto_accept_app_orders=True, auto_accept_only_if_paid_online=None)
        self.assertIn("auto_accept_only_if_paid_online", delivery_missing(settings, self.branch))

    def test_whatsapp_verification_lists_the_unset_otp_environment(self):
        settings = configure(self.branch, verification_mode="whatsapp")
        with self.settings(OTP_CODE_TTL_SECONDS=0, WHATSAPP_ACCESS_TOKEN=""):
            missing = delivery_missing(settings, self.branch)
        self.assertIn("otp.OTP_CODE_TTL_SECONDS", missing)
        self.assertIn("otp.WHATSAPP_ACCESS_TOKEN", missing)

    def test_distance_tiers_must_cover_the_radius(self):
        settings = configure(self.branch, fee_mode="distance_tiers")
        DistanceTier.objects.create(settings=settings, up_to_km=Decimal("3"), fee=Decimal("8"))
        self.assertIn("tiers.coverage", delivery_missing(settings, self.branch))
        DistanceTier.objects.create(settings=settings, up_to_km=Decimal("5"), fee=Decimal("12"))
        self.assertEqual(delivery_missing(settings, self.branch), [])

    def test_per_area_fee_needs_area_coverage_and_a_fee_on_every_area(self):
        settings = configure(self.branch, fee_mode="per_area")
        self.assertIn("fee_mode.per_area_needs_areas", delivery_missing(settings, self.branch))
        settings = configure(self.branch, coverage_mode="areas", fee_mode="per_area")
        area = DeliveryArea.objects.create(branch=self.branch, name_en="Olaya", eta_minutes=30)
        self.assertIn(f"areas.{area.pk}.fee", delivery_missing(settings, self.branch))

    def test_a_fee_needs_a_vat_category_unless_delivery_is_free(self):
        settings = configure(self.branch, delivery_fee_vat_category="")
        self.assertIn("delivery_fee_vat_category", delivery_missing(settings, self.branch))
        settings = configure(self.branch, fee_mode="free", delivery_fee_vat_category="")
        self.assertEqual(delivery_missing(settings, self.branch), [])

    def test_pickup_needs_restaurant_hours(self):
        settings = configure(self.branch)
        self.assertIn("restaurant_hours", pickup_missing(settings, self.branch))
        open_every_day(self.branch, HoursScope.RESTAURANT)
        self.assertEqual(pickup_missing(settings, self.branch), [])


class HoursTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B", timezone="UTC")

    def test_no_hours_means_closed(self):
        self.assertFalse(is_open(self.branch, HoursScope.DELIVERY, NOON))

    def test_a_normal_interval(self):
        OpeningInterval.objects.create(
            branch=self.branch, scope="delivery", weekday=2, opens_at=time(9, 0), closes_at=time(23, 0))
        self.assertTrue(is_open(self.branch, "delivery", NOON))
        self.assertFalse(is_open(self.branch, "delivery", datetime(2026, 12, 16, 8, 59, tzinfo=dt_timezone.utc)))
        self.assertFalse(is_open(self.branch, "delivery", datetime(2026, 12, 16, 23, 0, tzinfo=dt_timezone.utc)))

    def test_an_interval_past_midnight_continues_into_the_next_day(self):
        OpeningInterval.objects.create(
            branch=self.branch, scope="delivery", weekday=2, opens_at=time(18, 0), closes_at=time(2, 0))
        self.assertTrue(is_open(self.branch, "delivery", datetime(2026, 12, 16, 19, 0, tzinfo=dt_timezone.utc)))
        self.assertTrue(is_open(self.branch, "delivery", datetime(2026, 12, 17, 1, 0, tzinfo=dt_timezone.utc)))
        self.assertFalse(is_open(self.branch, "delivery", datetime(2026, 12, 17, 2, 0, tzinfo=dt_timezone.utc)))
        self.assertFalse(is_open(self.branch, "delivery", datetime(2026, 12, 16, 17, 0, tzinfo=dt_timezone.utc)))

    def test_hours_are_read_in_the_branch_timezone(self):
        self.branch.timezone = "Asia/Riyadh"  # UTC+3
        self.branch.save()
        OpeningInterval.objects.create(
            branch=self.branch, scope="delivery", weekday=2, opens_at=time(9, 0), closes_at=time(10, 0))
        self.assertTrue(is_open(self.branch, "delivery", datetime(2026, 12, 16, 6, 30, tzinfo=dt_timezone.utc)))
        self.assertFalse(is_open(self.branch, "delivery", datetime(2026, 12, 16, 9, 30, tzinfo=dt_timezone.utc)))

    def test_delivery_and_restaurant_hours_are_independent(self):
        OpeningInterval.objects.create(
            branch=self.branch, scope="restaurant", weekday=2, opens_at=time(9, 0), closes_at=time(23, 0))
        self.assertTrue(is_open(self.branch, "restaurant", NOON))
        self.assertFalse(is_open(self.branch, "delivery", NOON))


class ServiceCheckTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.settings = configure(self.branch)

    def check(self, point=NEAR, **kwargs):
        return check_serviceable(*point, branch=self.branch, now=NOON, **kwargs)

    def test_inside_the_radius_is_serviceable_with_the_owners_fee_and_minimum(self):
        result = self.check()
        self.assertTrue(result.serviceable)
        self.assertEqual(result.reason, "ok")
        self.assertAlmostEqual(float(result.distance_km), 4.0, delta=0.05)
        self.assertEqual(result.fee, Decimal("10.00"))
        self.assertEqual(result.min_order_amount, Decimal("30.00"))
        self.assertEqual(result.eta_minutes, math.ceil(Decimal(20) + Decimal(3) * result.distance_km))

    def test_outside_the_radius_is_refused(self):
        result = self.check(FAR)
        self.assertFalse(result.serviceable)
        self.assertEqual(result.reason, "out_of_range")

    def test_the_radius_is_whatever_the_owner_set(self):
        configure(self.branch, radius_km=Decimal("7"))
        self.assertTrue(self.check(FAR).serviceable)

    def test_switched_off_paused_incomplete_and_closed(self):
        configure(self.branch, delivery_enabled=False)
        self.assertEqual(self.check().reason, "delivery_disabled")
        configure(self.branch, paused=True)
        self.assertEqual(self.check().reason, "paused")
        configure(self.branch, paused=False, min_order_amount=None)
        self.assertEqual(self.check().reason, "not_configured")
        configure(self.branch, min_order_amount=Decimal("30"))
        self.branch.opening_intervals.all().delete()
        OpeningInterval.objects.create(
            branch=self.branch, scope="delivery", weekday=0, opens_at=time(9, 0), closes_at=time(10, 0))
        self.assertEqual(self.check().reason, "closed")

    def test_below_the_minimum_basket(self):
        result = self.check(subtotal=Decimal("29.99"))
        self.assertFalse(result.serviceable)
        self.assertEqual(result.reason, "below_minimum")
        self.assertEqual(result.fee, Decimal("10.00"))
        self.assertTrue(self.check(subtotal=Decimal("30")).serviceable)

    def test_invalid_coordinates_are_rejected(self):
        from rest_framework.exceptions import ValidationError
        from .services import parse_coordinates

        for lat, lng in ((91, 0), (0, 181), ("x", 0), (None, 0), (float("nan"), 0), (True, 0)):
            with self.assertRaises(ValidationError):
                parse_coordinates(lat, lng)

    def test_per_km_fee_with_the_owners_floor_and_ceiling(self):
        per_km = dict(fee_mode="per_km", base_fee=Decimal("5"), per_km=Decimal("2"))
        configure(self.branch, **per_km)
        result = self.check()
        self.assertEqual(result.fee, (Decimal(5) + Decimal(2) * result.distance_km).quantize(Decimal("0.01")))
        configure(self.branch, min_fee=Decimal("20"), **per_km)
        self.assertEqual(self.check().fee, Decimal("20.00"))
        configure(self.branch, min_fee=None, max_fee=Decimal("6"), **per_km)
        self.assertEqual(self.check().fee, Decimal("6.00"))

    def test_distance_bands(self):
        configure(self.branch, fee_mode="distance_tiers")
        DistanceTier.objects.create(settings=self.settings, up_to_km=Decimal("3"), fee=Decimal("8"))
        DistanceTier.objects.create(settings=self.settings, up_to_km=Decimal("6"), fee=Decimal("12"))
        self.assertEqual(self.check().fee, Decimal("12.00"))
        near = (24.7136 + 0.018, 46.6753)  # about 2 km
        self.assertEqual(self.check(near).fee, Decimal("8.00"))

    def test_free_delivery_above_an_amount_and_within_a_distance(self):
        configure(self.branch, free_delivery_above=Decimal("100"))
        self.assertEqual(self.check(subtotal=Decimal("99")).fee, Decimal("10.00"))
        self.assertEqual(self.check(subtotal=Decimal("100")).fee, Decimal("0.00"))
        configure(self.branch, free_delivery_above=None, free_within_km=Decimal("4.5"))
        self.assertEqual(self.check().fee, Decimal("0.00"))

    def test_peak_surcharge_applies_only_inside_its_window(self):
        PeakSurcharge.objects.create(
            settings=self.settings, weekdays=[2], start_time=time(11, 0), end_time=time(13, 0), amount=Decimal("3"))
        self.assertEqual(self.check().fee, Decimal("13.00"))
        other_day = check_serviceable(*NEAR, branch=self.branch, now=datetime(2026, 12, 17, 12, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(other_day.fee, Decimal("10.00"))

    def test_a_free_mode_never_adds_a_surcharge(self):
        configure(self.branch, fee_mode="free", delivery_fee_vat_category="")
        PeakSurcharge.objects.create(
            settings=self.settings, weekdays=[2], start_time=time(11, 0), end_time=time(13, 0), amount=Decimal("3"))
        self.assertEqual(self.check().fee, Decimal("0.00"))


class AreaCoverageTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.area = DeliveryArea.objects.create(
            branch=self.branch, name_en="Olaya", fee=Decimal("15"), eta_minutes=35, min_order_amount=Decimal("50"))
        configure(self.branch, coverage_mode="areas", fee_mode="per_area", radius_km=None)

    def test_an_area_is_required_and_supplies_fee_eta_and_minimum(self):
        self.assertEqual(check_serviceable(*NEAR, branch=self.branch, now=NOON).reason, "area_not_served")
        result = check_serviceable(*NEAR, branch=self.branch, area_id=self.area.pk, now=NOON)
        self.assertTrue(result.serviceable)
        self.assertEqual((result.fee, result.eta_minutes, result.min_order_amount),
                         (Decimal("15.00"), 35, Decimal("50.00")))

    def test_the_branch_is_found_from_the_area(self):
        result = check_serviceable(*NEAR, area_id=self.area.pk, now=NOON)
        self.assertEqual(result.branch_id, self.branch.pk)
        self.assertTrue(result.serviceable)

    def test_an_inactive_area_or_one_past_its_own_limit_is_refused(self):
        self.area.max_distance_km = Decimal("3")
        self.area.save()
        self.assertEqual(
            check_serviceable(*NEAR, branch=self.branch, area_id=self.area.pk, now=NOON).reason, "area_not_served")
        self.area.max_distance_km = None
        self.area.is_active = False
        self.area.save()
        self.assertEqual(
            check_serviceable(*NEAR, branch=self.branch, area_id=self.area.pk, now=NOON).reason, "area_not_served")


class NearestBranchTests(TestCase):
    def test_the_nearest_serving_branch_wins_and_failures_report_the_nearest(self):
        near = Branch.objects.create(name_en="Near", name_ar="Near")
        configure(near)
        far = Branch.objects.create(name_en="Far", name_ar="Far")
        configure(far)
        far.latitude, far.longitude = Decimal("24.700000"), Decimal("46.600000")
        far.save()
        result = check_serviceable(*NEAR, now=NOON)
        self.assertTrue(result.serviceable)
        self.assertEqual(result.branch_id, near.pk)

        nothing = check_serviceable(0.0, 0.0, now=NOON)
        self.assertFalse(nothing.serviceable)

    def test_no_branch_with_delivery_on_is_delivery_disabled(self):
        Branch.objects.create(name_en="B", name_ar="B")
        self.assertEqual(check_serviceable(*NEAR, now=NOON).reason, "delivery_disabled")


class CheckEndpointTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        configure(self.branch)
        self.client = APIClient()
        self.url = "/api/app/delivery/check/"

    def rates(self, **rates):
        return mock.patch.dict(FailClosedScopedRateThrottle.THROTTLE_RATES, rates)

    def test_it_refuses_while_its_rate_is_unset(self):
        with self.rates(**{"app-delivery-check": ""}):
            response = self.client.post(self.url, {"latitude": NEAR[0], "longitude": NEAR[1]}, format="json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "error.throttleNotConfigured"})

    def test_it_answers_once_the_rate_is_configured(self):
        with self.rates(**{"app-delivery-check": "1000/min"}):
            response = self.client.post(self.url, {"latitude": NEAR[0], "longitude": NEAR[1]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["serviceable"])
        self.assertEqual(response.data["fee"], Decimal("10.00"))

    def test_bad_coordinates_are_a_validation_error(self):
        with self.rates(**{"app-delivery-check": "1000/min"}):
            response = self.client.post(self.url, {"latitude": 999, "longitude": 0}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["latitude"], "error.locationInvalid")

    def test_areas_list_is_empty_unless_the_branch_uses_areas(self):
        self.assertEqual(self.client.get("/api/app/delivery/areas/").data, [])
        DeliveryArea.objects.create(branch=self.branch, name_en="Olaya", fee=Decimal("15"), eta_minutes=30)
        configure(self.branch, coverage_mode="areas", fee_mode="per_area", radius_km=None)
        rows = self.client.get("/api/app/delivery/areas/").data
        self.assertEqual([row["name_en"] for row in rows], ["Olaya"])
        self.assertEqual(rows[0]["fee"], Decimal("15.00"))


class PublicBranchTests(TestCase):
    def test_the_public_branch_carries_brand_colour_and_flags_but_no_coordinates(self):
        branch = Branch.objects.create(name_en="B", name_ar="B", brand_color="#112233")
        configure(branch)
        data = APIClient().get("/api/branches/public/").data
        self.assertEqual(data["brand_color"], "#112233")
        self.assertTrue(data["delivery"]["delivery_enabled"])
        self.assertTrue(data["delivery"]["delivery_open"])
        self.assertEqual(data["delivery"]["verification_mode"], "none")
        self.assertNotIn("latitude", data)
        self.assertNotIn("radius_km", data["delivery"])

    def test_an_unconfigured_branch_reads_as_off_and_unchosen(self):
        Branch.objects.create(name_en="B", name_ar="B")
        flags = APIClient().get("/api/branches/public/").data["delivery"]
        self.assertFalse(flags["delivery_enabled"])
        self.assertIsNone(flags["verification_mode"])
        self.assertIsNone(flags["cod_enabled"])


class AdminApiTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name_en="B", name_ar="B")
        self.manager = Staff.objects.create(branch=self.branch, name="M", role=StaffRole.MANAGER, password_hash="x")
        self.waiter = Staff.objects.create(branch=self.branch, name="W", role=StaffRole.WAITER, password_hash="x")
        self.client = APIClient()
        self.client.force_authenticate(user=self.manager)

    def test_only_owner_and_manager_may_read_or_change_settings(self):
        self.client.force_authenticate(user=self.waiter)
        self.assertEqual(self.client.get("/api/delivery/settings/").status_code, 403)
        self.assertEqual(self.client.patch("/api/delivery/settings/", {"paused": True}, format="json").status_code, 403)

    def test_reading_returns_an_empty_configuration_and_the_checklist(self):
        data = self.client.get("/api/delivery/settings/").data
        self.assertFalse(data["delivery_enabled"])
        self.assertIsNone(data["flat_fee"])
        self.assertIn("coverage_mode", data["missing_for_delivery"])

    def test_delivery_cannot_be_switched_on_while_anything_is_missing(self):
        response = self.client.patch("/api/delivery/settings/", {"delivery_enabled": True}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["delivery_enabled"], ["error.deliverySetupIncomplete"])
        self.assertIn("error.missing.coverage_mode", response.data["missing"])
        self.assertFalse(get_settings(self.branch).delivery_enabled)

    def test_a_complete_setup_can_be_switched_on_and_a_required_field_cannot_then_be_emptied(self):
        configure(self.branch, delivery_enabled=False)
        self.assertEqual(
            self.client.patch("/api/delivery/settings/", {"delivery_enabled": True}, format="json").status_code, 200)
        response = self.client.patch("/api/delivery/settings/", {"min_order_amount": None}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error.missing.min_order_amount", response.data["missing"])

    def test_fee_floor_may_not_exceed_the_ceiling(self):
        response = self.client.patch(
            "/api/delivery/settings/", {"min_fee": "9", "max_fee": "5"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_areas_tiers_surcharges_and_hours_are_scoped_and_validated(self):
        created = self.client.post("/api/delivery/areas/", {"name_en": "Olaya", "eta_minutes": 30}, format="json")
        self.assertEqual(created.status_code, 201)
        self.assertEqual(self.client.post("/api/delivery/areas/", {}, format="json").status_code, 400)

        other = Branch.objects.create(name_en="Other", name_ar="Other")
        DeliveryArea.objects.create(branch=other, name_en="Elsewhere")
        names = [row["name_en"] for row in self.client.get("/api/delivery/areas/").data["results"]]
        self.assertEqual(names, ["Olaya"])

        tier = {"up_to_km": "3", "fee": "8"}
        self.assertEqual(self.client.post("/api/delivery/tiers/", tier, format="json").status_code, 201)
        self.assertEqual(self.client.post("/api/delivery/tiers/", tier, format="json").status_code, 400)

        surcharge = {"weekdays": [4, 5], "start_time": "18:00", "end_time": "22:00", "amount": "3"}
        self.assertEqual(self.client.post("/api/delivery/surcharges/", surcharge, format="json").status_code, 201)
        self.assertEqual(self.client.post(
            "/api/delivery/surcharges/", {**surcharge, "weekdays": []}, format="json").status_code, 400)

        hours = {"scope": "delivery", "weekday": 2, "opens_at": "09:00", "closes_at": "12:00"}
        self.assertEqual(self.client.post("/api/delivery/hours/", hours, format="json").status_code, 201)
        overlapping = {**hours, "opens_at": "11:00", "closes_at": "14:00"}
        self.assertEqual(self.client.post("/api/delivery/hours/", overlapping, format="json").status_code, 400)
        same_time = {**hours, "opens_at": "15:00", "closes_at": "15:00"}
        self.assertEqual(self.client.post("/api/delivery/hours/", same_time, format="json").status_code, 400)
        later = {**hours, "opens_at": "13:00", "closes_at": "15:00"}
        self.assertEqual(self.client.post("/api/delivery/hours/", later, format="json").status_code, 201)
