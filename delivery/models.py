"""
Delivery / pickup configuration for the customer mobile app
(docs/mobile-app-plan.md §6.2).

THE RULE FOR THIS APP: nothing here has a built-in value. Every number, mode
and switch that decides what a customer is charged, how far a branch delivers
or when it accepts orders is chosen by the owner in the admin panel and stored
here. A field the owner has not filled in is NULL / blank, and
delivery/services.py reports it as missing instead of substituting a default —
`delivery_enabled` cannot be switched on while anything required is missing.

(The only literal defaults are the three plain off-switches `delivery_enabled`,
`pickup_enabled` and `paused`: "not on" is a state, not a number.)
"""

from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from accounts.models import Staff
from branches.models import Branch
from common.models import BaseModel
from zatca.vat import VatCategory


class CoverageMode(models.TextChoices):
    RADIUS = "radius", "Radius around the branch"
    AREAS = "areas", "Cities / areas"


class FeeMode(models.TextChoices):
    FREE = "free", "Free delivery"
    FLAT = "flat", "One flat fee"
    PER_KM = "per_km", "Base fee + per km"
    DISTANCE_TIERS = "distance_tiers", "Distance bands"
    PER_AREA = "per_area", "A fee per city/area"


class VerificationMode(models.TextChoices):
    NONE = "none", "No phone verification"
    WHATSAPP = "whatsapp", "WhatsApp code"
    SMS = "sms", "SMS code"


class HoursScope(models.TextChoices):
    RESTAURANT = "restaurant", "Restaurant (pickup)"
    DELIVERY = "delivery", "Delivery"


def _money():
    return models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0"))],
    )


def _km():
    return models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0.01"))],
    )


class DeliverySettings(models.Model):
    """One row per branch, created empty the first time it is read."""

    branch = models.OneToOneField(Branch, on_delete=models.CASCADE, related_name="delivery_settings")

    # -- switches ------------------------------------------------------
    delivery_enabled = models.BooleanField(default=False)
    pickup_enabled = models.BooleanField(default=False)
    # "Pause delivery" for a busy night. Not a coverage setting.
    paused = models.BooleanField(default=False)

    # -- coverage ------------------------------------------------------
    coverage_mode = models.CharField(max_length=8, choices=CoverageMode.choices, blank=True)
    radius_km = _km()  # used when coverage_mode = radius

    # -- fee -----------------------------------------------------------
    fee_mode = models.CharField(max_length=16, choices=FeeMode.choices, blank=True)
    flat_fee = _money()
    base_fee = _money()
    per_km = _money()
    min_fee = _money()
    max_fee = _money()
    free_delivery_above = _money()
    free_within_km = _km()
    # VAT category of the fee line on the invoice (M0 finding F1). An
    # accounting decision, so no built-in value.
    delivery_fee_vat_category = models.CharField(max_length=1, choices=VatCategory.CHOICES, blank=True)

    # -- ordering rules ------------------------------------------------
    min_order_amount = _money()
    est_prep_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    est_minutes_per_km = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0"))],
    )

    # -- payment -------------------------------------------------------
    cod_enabled = models.BooleanField(null=True, blank=True)
    cod_max_amount = _money()
    cod_max_amount_first_order = _money()
    online_payment_enabled = models.BooleanField(null=True, blank=True)
    # How long an unpaid online order may wait for its payment (M3).
    online_payment_window_minutes = models.PositiveSmallIntegerField(null=True, blank=True)

    # -- cashier -------------------------------------------------------
    auto_accept_app_orders = models.BooleanField(null=True, blank=True)
    auto_accept_only_if_paid_online = models.BooleanField(null=True, blank=True)
    # Required while auto-accept is off. The manager is alerted at half of it.
    cashier_accept_timeout_minutes = models.PositiveSmallIntegerField(null=True, blank=True)

    # -- optional follow-ups: OFF while empty (and listed as such in the admin) --
    # Minutes after delivery before the customer is asked to review; empty = no request is sent.
    review_request_delay_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    # A review at or below this rating alerts the managers; empty = no alert.
    low_rating_threshold = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)])

    # -- customer identity ---------------------------------------------
    verification_mode = models.CharField(max_length=8, choices=VerificationMode.choices, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "delivery settings"

    def __str__(self):
        return f"Delivery settings for {self.branch}"


class DeliveryArea(BaseModel):
    """A named city/area the branch serves (coverage_mode = areas)."""

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="delivery_areas")
    name_en = models.CharField(max_length=255, blank=True)
    name_ar = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=255, blank=True)
    fee = _money()  # needed when fee_mode = per_area
    min_order_amount = _money()  # overrides the branch minimum when set
    eta_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    # Optional safety bound: even inside the area, never further than this.
    max_distance_km = _km()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name_en", "name_ar", "id"]

    def __str__(self):
        return self.name_en or self.name_ar or f"Area {self.pk}"


class DistanceTier(models.Model):
    """fee_mode = distance_tiers: the fee for deliveries up to `up_to_km`."""

    settings = models.ForeignKey(DeliverySettings, on_delete=models.CASCADE, related_name="tiers")
    up_to_km = models.DecimalField(max_digits=6, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    fee = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0"))])

    class Meta:
        ordering = ["up_to_km"]
        constraints = [models.UniqueConstraint(fields=["settings", "up_to_km"], name="unique_tier_per_distance")]


class PeakSurcharge(models.Model):
    """An extra amount added to the fee during a weekly time window. A window
    that ends before it starts runs overnight."""

    settings = models.ForeignKey(DeliverySettings, on_delete=models.CASCADE, related_name="surcharges")
    label = models.CharField(max_length=120, blank=True)
    # 0 = Monday ... 6 = Sunday (Python's weekday()), the day the window STARTS.
    weekdays = models.JSONField(default=list)
    start_time = models.TimeField()
    end_time = models.TimeField()
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0"))])

    class Meta:
        ordering = ["id"]


class OpeningInterval(models.Model):
    """One opening interval on one weekday. A day can have several; no rows
    for a weekday means closed that day. closes_at earlier than opens_at means
    the interval runs past midnight into the next day. Times are in the
    branch's own timezone (Branch.timezone)."""

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="opening_intervals")
    scope = models.CharField(max_length=10, choices=HoursScope.choices)
    weekday = models.PositiveSmallIntegerField(validators=[MaxValueValidator(6)])
    opens_at = models.TimeField()
    closes_at = models.TimeField()

    class Meta:
        ordering = ["scope", "weekday", "opens_at"]


# -- one mobile-app order's delivery / pickup details --------------------------


class Fulfillment(models.TextChoices):
    DELIVERY = "delivery", "Delivery"
    PICKUP = "pickup", "Pickup"


class PaymentChoice(models.TextChoices):
    COD = "cod", "Cash on delivery / at pickup"
    ONLINE = "online", "Online (Moyasar)"


class DeliveryStatus(models.TextChoices):
    """What the customer is told. Deliberately NOT part of Order.status: adding
    states there would ripple through the kitchen, billing and reports
    (docs/mobile-app-plan.md §6.3). It follows the order status where the two
    overlap (delivery/orders.py sync_delivery_status)."""

    AWAITING_PAYMENT = "awaiting_payment", "Awaiting payment"
    PLACED = "placed", "Waiting for the restaurant"
    ACCEPTED = "accepted", "Accepted"
    PREPARING = "preparing", "Preparing"
    READY = "ready", "Ready"
    OUT_FOR_DELIVERY = "out_for_delivery", "Out for delivery"
    DELIVERED = "delivered", "Delivered"
    READY_FOR_PICKUP = "ready_for_pickup", "Ready for pickup"
    COLLECTED = "collected", "Collected"
    CANCELLED = "cancelled", "Cancelled"
    FAILED = "failed", "Delivery failed"


class OrderDelivery(models.Model):
    """The part of an app order that a dine-in order does not have. Address and
    contact are COPIED at order time, so editing the address book or deleting
    the account later never changes a placed order."""

    order = models.OneToOneField("orders.Order", on_delete=models.CASCADE, related_name="delivery_info")
    fulfillment = models.CharField(max_length=10, choices=Fulfillment.choices)
    delivery_status = models.CharField(max_length=20, choices=DeliveryStatus.choices)
    payment_choice = models.CharField(max_length=8, choices=PaymentChoice.choices)

    customer_name = models.CharField(max_length=255, blank=True)
    customer_phone = models.CharField(max_length=32, blank=True)
    address_line = models.CharField(max_length=255, blank=True)
    building = models.CharField(max_length=120, blank=True)
    floor = models.CharField(max_length=60, blank=True)
    apartment = models.CharField(max_length=60, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    area = models.ForeignKey(DeliveryArea, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    # Worked out by the server when the order was placed; never sent by the app.
    distance_km = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    eta_minutes = models.PositiveSmallIntegerField(null=True, blank=True)

    rider = models.ForeignKey(Staff, on_delete=models.SET_NULL, null=True, blank=True, related_name="deliveries")

    # Deadlines, fixed when the order is placed from the owner's settings of
    # that moment (so changing a setting never moves an order already waiting).
    payment_due_by = models.DateTimeField(null=True, blank=True)
    accept_by = models.DateTimeField(null=True, blank=True)
    manager_alert_at = models.DateTimeField(null=True, blank=True)
    manager_alerted_at = models.DateTimeField(null=True, blank=True)

    placed_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    # The last status the customer was pushed, so the same news is never sent twice.
    last_pushed_status = models.CharField(max_length=20, blank=True)
    # When the customer was asked to review (once).
    review_requested_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["delivery_status", "accept_by"], name="deliv_status_accept_by")]

    def __str__(self):
        return f"{self.fulfillment} for order {self.order_id} ({self.delivery_status})"


class DeliveryTick(models.Model):
    """One row: when `manage.py delivery_tick` last ran, so the admin can tell
    whether the scheduler is alive (M0 F7)."""

    last_run_at = models.DateTimeField()
