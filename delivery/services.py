"""
Delivery rules in one place (docs/mobile-app-plan.md §6.2): is this branch's
setup complete, is it open, does it serve this point, what does it charge.

Nothing here supplies a number of its own. Every threshold, fee and duration
is read from the owner's DeliverySettings; if a required one is empty the
answer is "not configured", never a guess.

The same functions answer the admin's setup checklist, the app's address check
and (M3) the order-creation transaction, so the three can never disagree.
"""

from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from branches.models import Branch
from common.geofence import distance_meters

from .models import (
    CoverageMode,
    DeliveryArea,
    DeliverySettings,
    FeeMode,
    HoursScope,
)
from .otp_config import missing_otp_settings

ZERO = Decimal("0.00")
CENT = Decimal("0.01")


# -- settings & setup checklist ------------------------------------------------


def get_settings(branch):
    """The branch's settings row, created empty on first use (seeds nothing)."""
    return DeliverySettings.objects.get_or_create(branch=branch)[0]


def _timezone_ok(branch):
    try:
        ZoneInfo(branch.timezone)
    except Exception:  # unknown key, empty string, missing tz database
        return False
    return True


def common_missing(settings, branch):
    """Setup that delivery and pickup both need. Names, not messages."""
    out = []
    if not settings.verification_mode:
        out.append("verification_mode")
    else:
        out += [f"otp.{name}" for name in missing_otp_settings(settings.verification_mode)]

    if settings.auto_accept_app_orders is None:
        out.append("auto_accept_app_orders")
    else:
        if settings.auto_accept_app_orders and settings.auto_accept_only_if_paid_online is None:
            out.append("auto_accept_only_if_paid_online")
        # Needed whenever some orders still wait for the cashier: auto-accept
        # off, or on for paid-online orders only (cash orders then wait).
        waits = not settings.auto_accept_app_orders or settings.auto_accept_only_if_paid_online
        if waits and not settings.cashier_accept_timeout_minutes:
            out.append("cashier_accept_timeout_minutes")

    if settings.cod_enabled is None:
        out.append("cod_enabled")
    elif settings.cod_enabled:
        for name in ("cod_max_amount", "cod_max_amount_first_order"):
            if getattr(settings, name) is None:
                out.append(name)
    if settings.online_payment_enabled is None:
        out.append("online_payment_enabled")
    elif settings.online_payment_enabled and not settings.online_payment_window_minutes:
        out.append("online_payment_window_minutes")
    if settings.cod_enabled is False and settings.online_payment_enabled is False:
        out.append("payment_method")

    if branch.latitude is None or branch.longitude is None:
        out.append("branch_location")
    if not _timezone_ok(branch):
        out.append("branch_timezone")
    return out


def delivery_missing(settings, branch):
    """Everything still empty that DELIVERY needs. [] means it may be switched on."""
    out = common_missing(settings, branch)
    areas = list(DeliveryArea.objects.filter(branch=branch, is_active=True))
    mode = settings.coverage_mode

    if not mode:
        out.append("coverage_mode")
    elif mode == CoverageMode.RADIUS:
        if not settings.radius_km:
            out.append("radius_km")
        if settings.est_prep_minutes is None:
            out.append("est_prep_minutes")
        if settings.est_minutes_per_km is None:
            out.append("est_minutes_per_km")
    elif mode == CoverageMode.AREAS:
        if not areas:
            out.append("areas")
        out += [f"areas.{area.pk}.eta_minutes" for area in areas if not area.eta_minutes]

    fee_mode = settings.fee_mode
    if not fee_mode:
        out.append("fee_mode")
    elif fee_mode == FeeMode.FLAT:
        if settings.flat_fee is None:
            out.append("flat_fee")
    elif fee_mode == FeeMode.PER_KM:
        for name in ("base_fee", "per_km"):
            if getattr(settings, name) is None:
                out.append(name)
    elif fee_mode == FeeMode.DISTANCE_TIERS:
        tiers = list(settings.tiers.all())
        if not tiers:
            out.append("tiers")
        elif mode == CoverageMode.RADIUS and settings.radius_km and tiers[-1].up_to_km < settings.radius_km:
            # A customer inside the radius but past the last band would have no fee.
            out.append("tiers.coverage")
        elif mode == CoverageMode.AREAS:
            out += [
                f"areas.{area.pk}.max_distance_km" for area in areas
                if area.max_distance_km is None or area.max_distance_km > tiers[-1].up_to_km
            ]
    elif fee_mode == FeeMode.PER_AREA:
        if mode != CoverageMode.AREAS:
            out.append("fee_mode.per_area_needs_areas")
        out += [f"areas.{area.pk}.fee" for area in areas if area.fee is None]
    if fee_mode and fee_mode != FeeMode.FREE and not settings.delivery_fee_vat_category:
        out.append("delivery_fee_vat_category")

    if settings.min_order_amount is None:
        out.append("min_order_amount")
    if not branch.opening_intervals.filter(scope=HoursScope.DELIVERY).exists():
        out.append("delivery_hours")
    return out


def optional_off(settings):
    """Optional features that are switched off because the owner has not set their number.
    Not a blocker for going live — shown beside the setup checklist so it is a choice, not a surprise."""
    out = []
    if not settings.review_request_delay_minutes:
        out.append("review_request_delay_minutes")
    if not settings.low_rating_threshold:
        out.append("low_rating_threshold")
    return out


def pickup_missing(settings, branch):
    out = common_missing(settings, branch)
    if not branch.opening_intervals.filter(scope=HoursScope.RESTAURANT).exists():
        out.append("restaurant_hours")
    return out


# -- hours ---------------------------------------------------------------------


def _in_weekly_window(local, weekdays, start, end):
    """Is `local` (an aware datetime in the branch's timezone) inside the
    window starting on one of `weekdays` (0 = Monday)? A window that ends
    before it starts runs past midnight into the next day."""
    if start == end:
        return False
    moment = local.time()
    day = local.weekday()
    if start < end:
        return day in weekdays and start <= moment < end
    if day in weekdays and moment >= start:
        return True
    return ((day - 1) % 7) in weekdays and moment < end


def _local(branch, now):
    return (now or timezone.now()).astimezone(ZoneInfo(branch.timezone))


def is_open(branch, scope, now=None):
    """Open now for `scope`, per the owner's entered hours. No hours = closed."""
    if not _timezone_ok(branch):
        return False
    local = _local(branch, now)
    return any(
        _in_weekly_window(local, {interval.weekday}, interval.opens_at, interval.closes_at)
        for interval in branch.opening_intervals.filter(scope=scope)
    )


# -- distance & fee ------------------------------------------------------------


def parse_coordinates(latitude, longitude):
    def number(value, field, low, high):
        if isinstance(value, bool):
            raise ValidationError({field: "error.locationInvalid"})
        try:
            result = float(value)
        except (TypeError, ValueError):
            raise ValidationError({field: "error.locationInvalid"})
        if not isfinite(result) or result < low or result > high:
            raise ValidationError({field: "error.locationInvalid"})
        return result

    return number(latitude, "latitude", -90, 90), number(longitude, "longitude", -180, 180)


def distance_km(branch, lat, lng):
    """Straight-line (haversine) distance in km, or None when the branch has no location."""
    if branch.latitude is None or branch.longitude is None:
        return None
    meters = distance_meters(float(branch.latitude), float(branch.longitude), lat, lng)
    return (Decimal(str(meters)) / Decimal(1000)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def surcharge_total(settings, branch, now):
    local = _local(branch, now)
    return sum(
        (surcharge.amount for surcharge in settings.surcharges.all()
         if _in_weekly_window(local, set(surcharge.weekdays), surcharge.start_time, surcharge.end_time)),
        ZERO,
    )


def compute_fee(settings, branch, *, distance, area, subtotal, now):
    """The delivery fee for this distance, or None when the owner's rules give
    no fee here (e.g. past the last distance band)."""
    mode = settings.fee_mode
    if mode == FeeMode.FREE:
        return ZERO
    if mode == FeeMode.FLAT:
        fee = settings.flat_fee
    elif mode == FeeMode.PER_KM:
        fee = settings.base_fee + settings.per_km * distance
        if settings.min_fee is not None and fee < settings.min_fee:
            fee = settings.min_fee
        if settings.max_fee is not None and fee > settings.max_fee:
            fee = settings.max_fee
    elif mode == FeeMode.DISTANCE_TIERS:
        fee = next((tier.fee for tier in settings.tiers.all() if distance <= tier.up_to_km), None)
    elif mode == FeeMode.PER_AREA:
        fee = area.fee if area is not None else None
    else:
        fee = None
    if fee is None:
        return None
    fee += surcharge_total(settings, branch, now)
    if settings.free_delivery_above is not None and subtotal is not None and subtotal >= settings.free_delivery_above:
        fee = ZERO
    if settings.free_within_km is not None and distance <= settings.free_within_km:
        fee = ZERO
    return fee.quantize(CENT, rounding=ROUND_HALF_UP)


def eta_minutes(settings, *, distance, area):
    if settings.coverage_mode == CoverageMode.AREAS:
        return area.eta_minutes if area is not None else None
    minutes = Decimal(settings.est_prep_minutes) + settings.est_minutes_per_km * distance
    return int(minutes.to_integral_value(rounding=ROUND_CEILING))


# -- the check -----------------------------------------------------------------


@dataclass
class ServiceCheck:
    serviceable: bool
    reason: str  # ok | delivery_disabled | paused | not_configured | closed | out_of_range | area_not_served | below_minimum
    branch_id: int | None = None
    distance_km: Decimal | None = None
    fee: Decimal | None = None
    min_order_amount: Decimal | None = None
    eta_minutes: int | None = None
    area_id: int | None = None

    def as_dict(self):
        return asdict(self)


def _evaluate(branch, lat, lng, *, area_id, subtotal, now):
    distance = distance_km(branch, lat, lng)
    base = {"branch_id": branch.pk, "distance_km": distance}
    settings = DeliverySettings.objects.filter(branch=branch).first()
    if settings is None or not settings.delivery_enabled:
        return ServiceCheck(False, "delivery_disabled", **base)
    if settings.paused:
        return ServiceCheck(False, "paused", **base)
    if delivery_missing(settings, branch):
        return ServiceCheck(False, "not_configured", **base)
    if not is_open(branch, HoursScope.DELIVERY, now):
        return ServiceCheck(False, "closed", **base)

    area = None
    if settings.coverage_mode == CoverageMode.AREAS:
        if area_id:
            area = DeliveryArea.objects.filter(pk=area_id, branch=branch, is_active=True).first()
        if area is None or (area.max_distance_km is not None and distance > area.max_distance_km):
            return ServiceCheck(False, "area_not_served", **base)
    elif distance > settings.radius_km:
        return ServiceCheck(False, "out_of_range", **base)

    fee = compute_fee(settings, branch, distance=distance, area=area, subtotal=subtotal, now=now)
    if fee is None:
        return ServiceCheck(False, "out_of_range", **base)
    minimum = area.min_order_amount if area is not None and area.min_order_amount is not None else settings.min_order_amount
    details = {
        **base, "fee": fee, "min_order_amount": minimum,
        "eta_minutes": eta_minutes(settings, distance=distance, area=area),
        "area_id": area.pk if area is not None else None,
    }
    if subtotal is not None and subtotal < minimum:
        return ServiceCheck(False, "below_minimum", **details)
    return ServiceCheck(True, "ok", **details)


def check_serviceable(lat, lng, *, branch=None, area_id=None, subtotal=None, now=None):
    """
    Can a customer at (lat, lng) be delivered to, and on what terms?

    With no `branch`, every branch that has delivery switched on is tried and
    the nearest one that serves the point wins; if none does, the nearest
    branch's reason is returned. The address check and the order itself
    (M3) both call this, so the client's earlier answer is never trusted.
    """
    now = now or timezone.now()
    if branch is None and area_id:
        area = DeliveryArea.objects.select_related("branch").filter(pk=area_id).first()
        branch = area.branch if area is not None else None
    branches = [branch] if branch is not None else list(
        Branch.objects.filter(delivery_settings__delivery_enabled=True).order_by("id")
    )
    if not branches:
        return ServiceCheck(False, "delivery_disabled")

    results = [_evaluate(b, lat, lng, area_id=area_id, subtotal=subtotal, now=now) for b in branches]
    farthest = Decimal("Infinity")

    def by_distance(result):
        return result.distance_km if result.distance_km is not None else farthest

    serviceable = [result for result in results if result.serviceable]
    return min(serviceable or results, key=by_distance)


# -- what the public branch endpoint may say ------------------------------------


def public_flags(branch):
    """The non-sensitive facts the customer app needs before it knows anything
    else. Unset values stay None: "the owner has not chosen", not a default."""
    settings = DeliverySettings.objects.filter(branch=branch).first()
    if settings is None:
        return {
            "delivery_enabled": False, "pickup_enabled": False, "paused": False,
            "delivery_open": False, "pickup_open": False, "coverage_mode": None,
            "verification_mode": None, "cod_enabled": None, "online_payment_enabled": None,
            "auto_accept_app_orders": None,
        }
    return {
        "delivery_enabled": settings.delivery_enabled,
        "pickup_enabled": settings.pickup_enabled,
        "paused": settings.paused,
        "delivery_open": settings.delivery_enabled and is_open(branch, HoursScope.DELIVERY),
        "pickup_open": settings.pickup_enabled and is_open(branch, HoursScope.RESTAURANT),
        "coverage_mode": settings.coverage_mode or None,
        "verification_mode": settings.verification_mode or None,
        "cod_enabled": settings.cod_enabled,
        "online_payment_enabled": settings.online_payment_enabled,
        "auto_accept_app_orders": settings.auto_accept_app_orders,
    }


def resolve_public_branch(raw_id):
    """`?branch=` when given, else the lowest id — the same single-branch
    convention PublicBranchView and PublicMenuView already use."""
    if raw_id in (None, ""):
        return Branch.objects.order_by("id").first()
    try:
        return Branch.objects.filter(pk=int(raw_id)).first()
    except (TypeError, ValueError):
        return None
