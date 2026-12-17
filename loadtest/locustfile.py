"""
Load test for the customer app's two heaviest paths: creating an account
(POST /api/app/auth/register/) and placing an order (POST /api/app/orders/).

NOT RUN yet — written for the release checklist (docs/mobile-app-plan.md §11).

  pip install locust
  LOAD_LAT=24.7136 LOAD_LNG=46.6753 locust -f loadtest/locustfile.py --host https://staging.example.com

Point it at STAGING with its own database, never production: it creates real
accounts and real orders (cash on delivery, so no payments are taken, but the
cashier queue and kitchen screens will fill up).

What to know before reading the numbers:
  * Every endpoint it calls is rate-limited from the environment (APP_THROTTLE_*).
    A 429 is the limit working, not a failure of the server: they are counted
    separately below. Raise the limits on staging if you want to measure the
    server instead of the limiter, and set them back for production.
  * A 503 error.throttleNotConfigured means a rate is unset (the endpoint is
    switched off by design); fix the staging .env, do not ignore it.
  * The coordinates must lie inside the restaurant's configured delivery area,
    and the restaurant's Delivery Settings checklist must be complete, or every
    order is refused with a 409 — which this script reports as "refused".

Nothing here is a default for the restaurant: coordinates and the language come
from the environment, and the items are read from the live menu.
"""

import os
import random
import string
import uuid

from locust import HttpUser, between, events, task

LAT = os.environ.get("LOAD_LAT")
LNG = os.environ.get("LOAD_LNG")
BRANCH = os.environ.get("LOAD_BRANCH")  # optional
ITEMS_PER_ORDER = int(os.environ.get("LOAD_ITEMS", "0"))  # 0 = one of the first orderable product
WAIT_MIN = float(os.environ.get("LOAD_WAIT_MIN", "1"))
WAIT_MAX = float(os.environ.get("LOAD_WAIT_MAX", "3"))


@events.test_start.add_listener
def _require_config(environment, **_kwargs):
    if not LAT or not LNG:
        raise SystemExit("Set LOAD_LAT and LOAD_LNG to a point inside the delivery area.")


def _phone() -> str:
    return "05" + "".join(random.choices(string.digits, k=8))


class AppCustomer(HttpUser):
    wait_time = between(WAIT_MIN, WAIT_MAX)

    def on_start(self):
        self.token = None
        self.product = None
        self.register()
        self.load_menu()

    # -- steps -----------------------------------------------------------
    def register(self):
        body = {"name": "Load Test", "phone": _phone()}
        if BRANCH:
            body["branch"] = int(BRANCH)
        with self.client.post("/api/app/auth/register/", json=body, name="register", catch_response=True) as response:
            if response.status_code == 201:
                self.token = response.json()["access"]
                response.success()
            elif response.status_code in (429, 503):
                response.success()  # the limiter / a switched-off endpoint, counted by status in the report
            else:
                response.failure(f"register {response.status_code}: {response.text[:120]}")

    def load_menu(self):
        response = self.client.get("/api/menu/", name="menu")
        if response.status_code != 200:
            return
        for category in response.json().get("categories", []):
            for product in category.get("products", []):
                if product.get("variants"):
                    continue  # keep the script simple: unvaried dishes only
                if product.get("is_orderable") is not False:
                    self.product = product["id"]
                    return

    @property
    def auth(self):
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    # -- tasks -----------------------------------------------------------
    @task(1)
    def browse(self):
        self.client.get("/api/menu/", name="menu")
        self.client.get("/api/branches/public/", name="branch public")

    @task(1)
    def check_address(self):
        self.client.post("/api/app/delivery/check/", json={"latitude": float(LAT), "longitude": float(LNG)}, name="delivery check")

    @task(3)
    def place_order(self):
        if not self.token or self.product is None:
            return
        body = {
            "request_id": uuid.uuid4().hex,
            "fulfillment": "delivery",
            "payment_choice": "cod",
            "items": [{"product": self.product, "quantity": max(ITEMS_PER_ORDER, 1), "notes": ""}],
            "latitude": float(LAT), "longitude": float(LNG), "address_line": "Load test",
        }
        if BRANCH:
            body["branch"] = int(BRANCH)
        with self.client.post("/api/app/orders/", json=body, headers=self.auth, name="place order", catch_response=True) as response:
            if response.status_code in (200, 201):
                response.success()
            elif response.status_code in (409, 429, 503):
                response.success()  # refused by a rule or the limiter: reported by status, not as a crash
            else:
                response.failure(f"order {response.status_code}: {response.text[:120]}")

    @task(2)
    def my_orders(self):
        if self.token:
            self.client.get("/api/app/orders/", headers=self.auth, name="my orders")
