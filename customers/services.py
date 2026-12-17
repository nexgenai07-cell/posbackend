from django.db import transaction
from django.utils import timezone

from .models import Customer, CustomerAddress, MarketingConsent

# Arabic-Indic (U+0660–0669) and Extended Arabic-Indic / Persian (U+06F0–06F9)
# digits, mapped to ASCII. Customers on Arabic keyboards type these.
_DIGIT_MAP = {**{0x0660 + i: str(i) for i in range(10)}, **{0x06F0 + i: str(i) for i in range(10)}}

# Mobile numbers are compared on their last 9 digits: that is the subscriber
# number in both Saudi (05x xxx xxxx -> 5xxxxxxxx) and Pakistani
# (03xx xxxxxxx -> 3xxxxxxxxx keeps 9 of its 10) notation, whatever prefix
# (0, +966, 966, 00966, +92 ...) the customer typed.
PHONE_MATCH_DIGITS = 9


def normalize_phone(phone):
    """ASCII digits only, Arabic/Persian digits converted, a leading "00" dropped."""
    digits = "".join(ch for ch in str(phone or "").translate(_DIGIT_MAP) if ch.isascii() and ch.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    return digits


def phone_key(phone):
    """The comparable part of a phone number, or "" when it is too short to match."""
    digits = normalize_phone(phone)
    return digits[-PHONE_MATCH_DIGITS:] if len(digits) >= PHONE_MATCH_DIGITS else ""


def phones_match(first, second):
    key = phone_key(first)
    return bool(key) and key == phone_key(second)


def find_or_create_customer(branch, phone, name=""):
    """
    Find-or-create by (branch, phone), restoring a soft-deleted row instead of
    ever inserting a duplicate (the unique_phone_per_branch constraint would
    otherwise reject it) — shared by CustomerViewSet.create() (POS payment
    screen) and the public QR order-creation endpoint, so neither reimplements
    the soft-delete-restore rule on its own.

    Matching is by phones_match(), so "+966 50 123 4567" finds the customer who
    first typed "0501234567". A new customer keeps the phone as they typed it.
    """
    raw = str(phone or "").strip()
    digits = normalize_phone(raw)
    existing = next(
        # Only rows with no app account: those are the POS/QR customers this
        # function has always matched by phone. An app account's row is never
        # found (or merged into) by a typed phone number.
        (customer for customer in Customer.all_objects.filter(branch=branch, account__isnull=True).order_by("pk")
         # Exact digits as a fallback, so a number too short to phone_key()
         # still finds its own row instead of tripping the unique constraint.
         if phones_match(customer.phone, raw) or (digits and normalize_phone(customer.phone) == digits)),
        None,
    )
    if existing:
        if existing.is_deleted:
            existing.is_deleted = False
            existing.save(update_fields=["is_deleted", "updated_at"])
        return existing, False
    customer = Customer.objects.create(branch=branch, phone=raw, name=name or "")
    return customer, True


def customer_for_account(branch, account, name=""):
    """
    The branch `Customer` row an app account's orders belong to, created on
    the account's first order there (docs/mobile-app-plan.md §6.1).

    * Unverified phone: one row per (branch, account), created directly. It is
      NOT matched by phone, so typing someone else's number can never attach
      you to their history, and two accounts with the same typed number get
      two rows.
    * Verified phone: the phone is proven, so the account links to the
      branch's existing POS/QR customer for that number (or a new one), as
      the QR flow always has.

    The account's marketing choice is copied onto a newly linked row; it is
    never copied over a choice the row already holds.
    """
    with transaction.atomic():
        existing = Customer.all_objects.filter(branch=branch, account=account).first()
        if existing is not None:
            if existing.is_deleted:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted", "updated_at"])
            return existing

        display_name = name or account.name
        if account.phone_verified_at:
            customer, _ = find_or_create_customer(branch, account.phone, display_name)
            customer.account = account
            customer.save(update_fields=["account", "updated_at"])
        else:
            customer = Customer.objects.create(
                branch=branch, account=account, phone=account.phone, name=display_name,
            )

        if account.marketing_consent != MarketingConsent.UNKNOWN and customer.marketing_consent == MarketingConsent.UNKNOWN:
            customer.marketing_consent = account.marketing_consent
            customer.consent_changed_at = account.consent_changed_at or timezone.now()
            customer.save(update_fields=["marketing_consent", "consent_changed_at", "updated_at"])
        return customer


def delete_account(account):
    """
    The customer deletes their account (an app-store requirement).

    Personal details are removed; what accounting needs stays. Branch
    `Customer` rows keep their orders but lose the name and phone, are
    unlinked from the account and are marked opted out so no campaign can
    reach them. Saved addresses are deleted outright.
    """
    with transaction.atomic():
        for customer in Customer.all_objects.filter(account=account):
            customer.account = None
            customer.name = ""
            # A placeholder, not a phone: also keeps unique_phone_per_branch
            # satisfied now that the row has no account.
            customer.phone = f"deleted-{customer.pk}"
            customer.marketing_consent = MarketingConsent.OPTED_OUT
            customer.consent_changed_at = timezone.now()
            customer.save(update_fields=[
                "account", "name", "phone", "marketing_consent", "consent_changed_at", "updated_at",
            ])
        CustomerAddress.all_objects.filter(account=account).hard_delete()
        account.phone = ""
        account.phone_key = ""
        account.name = ""
        account.phone_verified_at = None
        account.marketing_consent = MarketingConsent.OPTED_OUT
        account.deleted_at = timezone.now()
        account.is_deleted = True
        account.save()
