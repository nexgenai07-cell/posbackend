"""
What one-time codes need before they may be sent. Every value comes from the
environment (config/settings.py) with no built-in number: a blank/zero value
is "not configured", and OTP is refused until all of them are set. Kept here,
beside the owner's other delivery settings, so the admin's setup checklist can
list exactly what is missing.
"""

from django.conf import settings

from .models import VerificationMode

# Needed whenever verification is on, whichever channel carries the code.
_COMMON = (
    "OTP_CODE_TTL_SECONDS",
    "OTP_MAX_VERIFY_ATTEMPTS",
    "OTP_MAX_SENDS",
    "OTP_SEND_WINDOW_SECONDS",
)
# Per channel. SMS has no provider wired up yet, so it can never be complete.
_CHANNEL = {
    VerificationMode.WHATSAPP.value: (
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_OTP_TEMPLATE_NAME",
        "WHATSAPP_OTP_TEMPLATE_LANGUAGE",
    ),
    VerificationMode.SMS.value: ("SMS_PROVIDER",),
}


def missing_otp_settings(mode):
    """Setting names that are empty for this verification mode; [] when none
    is needed (mode `none`) or everything is set."""
    mode = str(mode)
    if mode not in _CHANNEL:
        return []
    return [name for name in _COMMON + _CHANNEL[mode] if not getattr(settings, name, None)]


class OtpNotConfigured(Exception):
    """OTP was requested but a required setting is empty (fail closed)."""

    def __init__(self, missing):
        super().__init__("OTP is not configured: " + ", ".join(missing))
        self.missing = missing


def require_otp_configured(mode):
    missing = missing_otp_settings(mode)
    if missing:
        raise OtpNotConfigured(missing)
