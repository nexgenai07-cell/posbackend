"""
Push notifications to the customer app through Expo's push service
(docs/mobile-app-plan.md §6.8).

Best-effort by design: a push never delays or fails the order. It runs after
the database commit, in the caller's thread, with a short timeout, and every
error is logged and swallowed. The wording lives here (ar/en) rather than in
the app because the app may be closed; it is keyed by the order's delivery
status, so there is one place to change it.
"""

import logging

import requests
from django.conf import settings
from django.db import transaction

from .models import DeviceToken

logger = logging.getLogger("notifications.push")

_TIMEOUT_SECONDS = (3, 5)

# status -> (title, body) per language. The order number is appended by send_order_push.
_TEXT = {
    "accepted": {"ar": ("تم قبول طلبك", "المطعم بدأ تجهيز طلبك"), "en": ("Order accepted", "The restaurant is preparing your order")},
    "ready_for_pickup": {"ar": ("طلبك جاهز", "يمكنك استلام طلبك الآن"), "en": ("Order ready", "You can collect your order now")},
    "out_for_delivery": {"ar": ("طلبك في الطريق", "المندوب في طريقه إليك"), "en": ("On the way", "Your order is out for delivery")},
    "delivered": {"ar": ("تم التوصيل", "بالهناء والشفاء! قيّم تجربتك"), "en": ("Delivered", "Enjoy! Tell us how it was")},
    "collected": {"ar": ("تم الاستلام", "شكرًا لك! قيّم تجربتك"), "en": ("Collected", "Thank you! Tell us how it was")},
    "cancelled": {"ar": ("تم إلغاء طلبك", "تم إلغاء الطلب. سيُرد المبلغ تلقائيًا إن كنت قد دفعت"),
                  "en": ("Order cancelled", "Your order was cancelled. Any online payment is refunded automatically")},
    "failed": {"ar": ("تعذّر التوصيل", "تعذّر توصيل طلبك، سنتواصل معك"), "en": ("Delivery failed", "We could not deliver your order; we will contact you")},
}


def _send(messages):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if getattr(settings, "EXPO_ACCESS_TOKEN", ""):
        headers["Authorization"] = f"Bearer {settings.EXPO_ACCESS_TOKEN}"
    try:
        response = requests.post(settings.EXPO_PUSH_URL, json=messages, headers=headers, timeout=_TIMEOUT_SECONDS)
        body = response.json()
    except (requests.RequestException, ValueError):
        logger.exception("Expo push request failed")
        return
    for message, ticket in zip(messages, body.get("data", []) if isinstance(body, dict) else []):
        if ticket.get("status") == "error" and (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
            DeviceToken.objects.filter(token=message["to"]).delete()


def send_order_push(order, delivery_status):
    """Tell every device of the order's customer where the order is now."""
    account = order.customer.account if order.customer_id else None
    texts = _TEXT.get(str(delivery_status))
    if account is None or texts is None or not settings.EXPO_PUSH_URL:
        return
    title, body = texts.get(account.language or "ar", texts["ar"])
    tokens = list(DeviceToken.objects.filter(account=account).values_list("token", flat=True))
    if not tokens:
        return
    data = {"order_id": order.pk, "delivery_status": str(delivery_status)}
    messages = [{"to": token, "title": title, "body": f"#{order.order_number} · {body}", "data": data,
                 "sound": "default"} for token in tokens]
    _send(messages)


_REVIEW_TEXT = {
    "ar": ("كيف كان طلبك؟", "قيّم تجربتك مع المطعم"),
    "en": ("How was your order?", "Tell us how it was"),
}


def push_review_request(order):
    """One "please review" push (the delay is the owner's setting; see delivery.orders.send_review_requests)."""
    account = order.customer.account if order.customer_id else None
    if account is None or not settings.EXPO_PUSH_URL:
        return
    tokens = list(DeviceToken.objects.filter(account=account).values_list("token", flat=True))
    if not tokens:
        return
    title, body = _REVIEW_TEXT.get(account.language or "ar", _REVIEW_TEXT["ar"])
    data = {"order_id": order.pk, "delivery_status": "review_request"}
    try:
        _send([{"to": token, "title": title, "body": f"#{order.order_number} · {body}", "data": data,
                "sound": "default"} for token in tokens])
    except Exception:
        logger.exception("Review request push for order %s failed", order.pk)


def push_order_update(order):
    """After commit, never inside the order's transaction, and never raising."""
    status = order.delivery_info.delivery_status
    if str(status) not in _TEXT:
        return
    order_pk = order.pk

    def run():
        try:
            from delivery.models import OrderDelivery
            from orders.models import Order

            # Claim this status first: only the caller that moves it from the
            # last pushed one sends, so accept + sync never both push it.
            claimed = OrderDelivery.objects.filter(order_id=order_pk).exclude(last_pushed_status=status).update(
                last_pushed_status=status)
            if not claimed:
                return
            send_order_push(Order.objects.select_related("customer", "delivery_info").get(pk=order_pk), status)
        except Exception:  # a push must never break an order
            logger.exception("Push for order %s failed", order_pk)

    transaction.on_commit(run)
