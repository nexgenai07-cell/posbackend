"""
Push notifications to the staff app, for the three things that need someone to
act while the app is closed: a waiter's new order or ready dishes, a new
kitchen ticket, and a rider's new delivery.

Hooked into realtime.publisher.publish_staff_event, so the recipients are
exactly the ones the live screens are already told about. Sent after commit on
a background thread: a slow push service never delays an order.
"""

import logging
import threading

from django.conf import settings
from django.db import transaction

from .models import StaffDeviceToken
from .push import _send

logger = logging.getLogger("notifications.staff_push")

_TEXT = {
    "order:assigned": ("New order for you", "طلب جديد لك"),
    "order:ready": ("Order ready to serve", "الطلب جاهز للتقديم"),
    "order:handed_over": ("Pick up from the kitchen", "استلم الطلب من المطبخ"),
    "order:kitchen_new": ("New kitchen ticket", "طلب جديد للمطبخ"),
    "order:rider_assigned": ("New delivery for you", "توصيلة جديدة لك"),
}


def _messages(staff_id, name, order_id, order_number):
    tokens = StaffDeviceToken.objects.filter(staff_id=staff_id, staff__is_active=True).values_list("token", flat=True)
    en, ar = _TEXT[name]
    return [{"to": token, "title": en, "body": f"#{order_number} · {ar}" if order_number else ar,
             "data": {"event": name, "order_id": order_id}, "sound": "default", "channelId": "orders",
             "priority": "high"} for token in tokens]


def push_staff_event(staff_id, name, payload):
    if name not in _TEXT or not settings.EXPO_PUSH_URL:
        return

    def run():
        try:
            messages = _messages(staff_id, name, payload.get("order_id"), payload.get("order_number"))
            # Only the network call leaves the request thread; no database work there.
            if messages:
                threading.Thread(target=_send, args=(messages,), daemon=True).start()
        except Exception:  # a push must never break an order
            logger.exception("Staff push %s for staff %s failed", name, staff_id)

    transaction.on_commit(run)
