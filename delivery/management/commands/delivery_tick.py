"""
Runs the timed work of mobile-app orders: manager alert at half the cashier's
accept time, cancel + refund at the full time, expiry of unpaid online orders,
refunds for late payments, and refund retries.

The repo deliberately has no task queue (docs/backend-plan.md), so the OS
scheduler runs this, like zatca_retry_queue — once a minute is the intended
rhythm (timeouts are accurate to one run). Safe to run twice at once.

    python manage.py delivery_tick
"""

from django.core.management.base import BaseCommand

from delivery.orders import run_tick


class Command(BaseCommand):
    help = "Alert on, time out and refund mobile-app orders (run every minute by the scheduler)."

    def handle(self, *args, **options):
        counts = run_tick()
        self.stdout.write(" ".join(f"{name}={value}" for name, value in counts.items()))
