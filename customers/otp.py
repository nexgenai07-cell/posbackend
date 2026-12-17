"""
One-time phone codes, used only when a branch's verification_mode is
`whatsapp` or `sms` (docs/mobile-app-plan.md §4A).

Fail closed: every limit comes from settings with no built-in number, and
`require_otp_configured` refuses to send or check anything while any of them
(or the channel's credentials) is empty. The code is never stored, only a keyed
hash of it.
"""

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from delivery.models import VerificationMode
from delivery.otp_config import OtpNotConfigured, require_otp_configured  # noqa: F401 (re-exported)

from .models import PhoneOtp
from .services import phone_key

logger = logging.getLogger("customers.otp")


class OtpError(Exception):
    """A refusal the API reports as {"error": code}."""

    def __init__(self, code, status_code):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class OtpDeliveryFailed(Exception):
    pass


def _hash(key, code):
    return hmac.new(settings.SECRET_KEY.encode(), f"{key}:{code}".encode(), hashlib.sha256).hexdigest()


class WhatsAppOtpSender:
    """Sends the code with an approved WhatsApp *authentication* template.

    The component layout below is the one Meta's authentication templates use
    (the code as the body parameter and again as the copy-code/url button
    parameter). It must match the template that was approved; check it when
    verification is first switched on.
    """

    def send(self, phone, code):
        from marketing.senders import REQUEST_TIMEOUT_SECONDS
        from marketing.services import to_international

        number = to_international(phone)
        if not number:
            raise OtpDeliveryFailed("invalid phone")
        url = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "to": number,
            "type": "template",
            "template": {
                "name": settings.WHATSAPP_OTP_TEMPLATE_NAME,
                "language": {"code": settings.WHATSAPP_OTP_TEMPLATE_LANGUAGE},
                "components": [
                    {"type": "body", "parameters": [{"type": "text", "text": code}]},
                    {"type": "button", "sub_type": "url", "index": "0",
                     "parameters": [{"type": "text", "text": code}]},
                ],
            },
        }
        try:
            response = requests.post(
                url, json=payload, headers={"Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            logger.exception("WhatsApp OTP request failed")
            raise OtpDeliveryFailed("unreachable")
        if not response.ok:
            logger.warning("WhatsApp OTP rejected with HTTP %s", response.status_code)
            raise OtpDeliveryFailed(f"http {response.status_code}")


def sender_for(mode):
    if mode == VerificationMode.WHATSAPP:
        return WhatsAppOtpSender()
    # SMS has no provider wired up; require_otp_configured already refuses it.
    raise OtpNotConfigured(["SMS_PROVIDER"])


def send_code(mode, phone, ip=None):
    require_otp_configured(mode)
    key = phone_key(phone)
    if not key:
        raise OtpError("error.phoneInvalid", 400)

    now = timezone.now()
    window_start = now - timedelta(seconds=settings.OTP_SEND_WINDOW_SECONDS)
    if PhoneOtp.objects.filter(phone_key=key, created_at__gte=window_start).count() >= settings.OTP_MAX_SENDS:
        raise OtpError("error.otpSendLimit", 429)

    code = f"{secrets.randbelow(10 ** 6):06d}"
    otp = PhoneOtp.objects.create(
        phone_key=key, code_hash=_hash(key, code), ip=ip,
        expires_at=now + timedelta(seconds=settings.OTP_CODE_TTL_SECONDS),
    )
    try:
        sender_for(mode).send(phone, code)
    except OtpDeliveryFailed:
        # Keep the row (it still counts toward the send limit) but make it unusable.
        otp.consumed_at = now
        otp.save(update_fields=["consumed_at"])
        raise OtpError("error.otpDeliveryFailed", 502)


def verify_code(mode, phone, code):
    """Raises OtpError unless `code` is the live code for `phone`; consumes it on success."""
    require_otp_configured(mode)
    key = phone_key(phone)
    if not key:
        raise OtpError("error.phoneInvalid", 400)

    now = timezone.now()
    # Decided inside the lock but raised after the commit, so a wrong guess's
    # attempt counter is saved instead of rolled back with the exception.
    failure = None
    with transaction.atomic():
        otp = (PhoneOtp.objects.select_for_update()
               .filter(phone_key=key, consumed_at__isnull=True, expires_at__gt=now).order_by("-id").first())
        if otp is None:
            failure = OtpError("error.otpInvalid", 400)
        elif otp.attempts >= settings.OTP_MAX_VERIFY_ATTEMPTS:
            failure = OtpError("error.otpTooManyAttempts", 429)
        else:
            otp.attempts += 1
            if hmac.compare_digest(otp.code_hash, _hash(key, str(code).strip())):
                otp.consumed_at = now
            else:
                failure = OtpError("error.otpInvalid", 400)
            otp.save(update_fields=["attempts", "consumed_at"])
    if failure is not None:
        raise failure
