"""
Throttling that refuses instead of silently allowing.

DRF's ScopedRateThrottle has two failure modes that are wrong for an endpoint
that sends SMS/WhatsApp messages or creates customer accounts:

  * a scope with no entry in DEFAULT_THROTTLE_RATES raises ImproperlyConfigured,
    which surfaces as a 500, and
  * a scope whose rate is None (or empty) means "no limit at all".

`FailClosedScopedRateThrottle` turns both into one clear answer: the endpoint
is switched off (503 error.throttleNotConfigured) until the operator has set a
real rate for its scope. There is no built-in number to fall back on.
"""

from rest_framework.exceptions import APIException
from rest_framework.throttling import ScopedRateThrottle


class ThrottleNotConfigured(APIException):
    status_code = 503
    default_detail = "error.throttleNotConfigured"
    default_code = "throttle_not_configured"


class FailClosedScopedRateThrottle(ScopedRateThrottle):
    def allow_request(self, request, view):
        scope = getattr(view, self.scope_attr, None)
        # A view that uses this class without naming a scope is a bug; refuse
        # rather than leave it unthrottled.
        if not scope or not self.THROTTLE_RATES.get(scope):
            raise ThrottleNotConfigured()
        return super().allow_request(request, view)
