from django.test import SimpleTestCase

from .sentry import init_sentry, scrub_event


class SentryScrubTests(SimpleTestCase):
    def test_nothing_personal_survives_the_scrubber(self):
        event = {
            "message": "boom",
            "request": {"url": "https://x/api/app/orders/", "data": {"phone": "0501234567"}, "headers": {"Authorization": "Bearer abc"}},
            "user": {"id": 7, "ip_address": "1.2.3.4"},
            "extra": {"address": "Street 1"},
            "breadcrumbs": [{"message": "GET /api/app/me/"}],
            "contexts": {"device": {"name": "Ali's phone"}},
            "exception": {"values": [{"stacktrace": {"frames": [{"function": "post", "vars": {"phone": "0501234567"}}]}}]},
        }
        clean = scrub_event(event)
        for key in ("request", "user", "extra", "breadcrumbs", "contexts"):
            self.assertNotIn(key, clean)
        self.assertNotIn("vars", clean["exception"]["values"][0]["stacktrace"]["frames"][0])
        self.assertEqual(clean["message"], "boom")
        self.assertEqual(clean["exception"]["values"][0]["stacktrace"]["frames"][0]["function"], "post")

    def test_it_stays_off_without_a_dsn(self):
        self.assertFalse(init_sentry(""))
