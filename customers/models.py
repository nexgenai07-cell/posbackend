from django.db import models

from branches.models import Branch
from common.models import BaseModel


class MarketingConsent(models.TextChoices):
    """
    Three states, not a boolean, because "we never asked" and "they said no"
    are different permissions, and collapsing them into False would make an
    unasked customer permanently unreachable the moment opt-in tracking
    started. Campaign audiences choose which states they accept
    (marketing/models.py's AudienceConsent): WhatsApp's Business Policy wants
    OPTED_IN before a template goes out over the Cloud API, while a manual
    send from the owner's own phone can reasonably include UNKNOWN. OPTED_OUT
    is never targetable by either.
    """

    UNKNOWN = "unknown", "Never asked"
    OPTED_IN = "opted_in", "Opted in"
    OPTED_OUT = "opted_out", "Opted out"


class Language(models.TextChoices):
    ARABIC = "ar", "Arabic"
    ENGLISH = "en", "English"


class CustomerAccount(BaseModel):
    """
    Someone who orders through the customer mobile app (docs/mobile-app-plan.md
    §6.1). Global, not per branch — the per-branch `Customer` row is what
    reports and marketing read, and is linked through `Customer.account`
    (customers/services.py `customer_for_account`).

    The account is created silently at the first checkout from the name and
    phone the customer typed; there is no sign-up screen.

    `phone` is an identity ONLY once it has been verified by a one-time code
    (`phone_verified_at`). Until then it is just contact details that anyone
    could have typed, so it is deliberately NOT unique and never used to look
    an account or its orders up. `phone_key` (the comparable last digits, see
    customers/services.phone_key) is what the verified-only uniqueness rule
    constrains.
    """

    phone = models.CharField(max_length=32)
    phone_key = models.CharField(max_length=16, blank=True, db_index=True)
    name = models.CharField(max_length=255, blank=True)
    language = models.CharField(max_length=2, choices=Language.choices, blank=True)
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    marketing_consent = models.CharField(
        max_length=10, choices=MarketingConsent.choices, default=MarketingConsent.UNKNOWN
    )
    consent_changed_at = models.DateTimeField(null=True, blank=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    # A blocked account can browse but cannot place orders (set by owner/manager).
    is_blocked = models.BooleanField(default=False)
    blocked_at = models.DateTimeField(null=True, blank=True)
    blocked_reason = models.CharField(max_length=255, blank=True)

    # DRF's IsAuthenticated asks the request's user for these.
    is_authenticated = True
    is_anonymous = False

    class Meta:
        ordering = ["id"]
        constraints = [
            # One live account per VERIFIED phone. Unverified accounts may
            # share a number (nothing proves who typed it).
            models.UniqueConstraint(
                fields=["phone_key"],
                condition=models.Q(phone_verified_at__isnull=False, is_deleted=False) & ~models.Q(phone_key=""),
                name="unique_verified_account_phone",
            ),
        ]

    def __str__(self):
        return self.name or self.phone or f"Account {self.pk}"


class CustomerAddress(BaseModel):
    account = models.ForeignKey(CustomerAccount, on_delete=models.CASCADE, related_name="addresses")
    label = models.CharField(max_length=60, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    address_line = models.CharField(max_length=255)
    building = models.CharField(max_length=120, blank=True)
    floor = models.CharField(max_length=60, blank=True)
    apartment = models.CharField(max_length=60, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    # Set when the branch uses coverage by cities/areas and the customer chose one.
    area = models.ForeignKey("delivery.DeliveryArea", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_default", "id"]


class PhoneOtp(models.Model):
    """A one-time code sent to a phone (only when verification is switched on).
    The code itself is never stored, only a keyed hash of it."""

    phone_key = models.CharField(max_length=16, db_index=True)
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class Customer(BaseModel):
    """
    The per-branch customer record that orders, reports and marketing point
    at. Rows without an `account` come from the POS and the QR/web flows and
    are matched by phone exactly as before. A row WITH an `account` belongs to
    one app account and is never found by phone (see customers/services.py).
    """

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="customers")
    phone = models.CharField(max_length=32)
    name = models.CharField(max_length=255, blank=True)
    last_order_at = models.DateTimeField(null=True, blank=True)
    marketing_consent = models.CharField(
        max_length=10, choices=MarketingConsent.choices, default=MarketingConsent.UNKNOWN
    )
    # When the state last changed, kept for the "prove you had consent"
    # question PDPL asks after the fact. Null while consent is UNKNOWN.
    consent_changed_at = models.DateTimeField(null=True, blank=True)
    account = models.ForeignKey(
        CustomerAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="branch_customers"
    )

    class Meta:
        constraints = [
            # Unchanged for POS/QR customers; app-account rows are exempt so
            # two unverified accounts can hold the same typed number.
            models.UniqueConstraint(
                fields=["branch", "phone"], condition=models.Q(account__isnull=True),
                name="unique_phone_per_branch",
            ),
            models.UniqueConstraint(
                fields=["branch", "account"], condition=models.Q(account__isnull=False),
                name="unique_account_per_branch",
            ),
        ]

    def __str__(self):
        return self.name or self.phone


class CustomerMergeLog(models.Model):
    """Who merged which branch customer rows into which, and what moved
    (docs/mobile-app-plan.md §6.1). A merge is never automatic and never silent."""

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="customer_merges")
    kept = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, related_name="+")
    merged_ids = models.JSONField(default=list)
    merged_phones = models.JSONField(default=list)
    orders_moved = models.PositiveIntegerField(default=0)
    bills_moved = models.PositiveIntegerField(default=0)
    reviews_moved = models.PositiveIntegerField(default=0)
    merged_by = models.ForeignKey("accounts.Staff", on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
