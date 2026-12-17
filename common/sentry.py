"""
Error reporting that carries no personal data.

Sentry is switched on only when SENTRY_DSN is set. This restaurant's customers'
names, phone numbers, addresses and locations arrive in request bodies, headers
and local variables, so the scrubber below removes every one of those places
BEFORE an event leaves the server; what is left is the error, the code location
and the request path. `send_default_pii` stays off.
"""

_REMOVED = ("request", "user", "extra", "breadcrumbs", "contexts")


def scrub_event(event, hint=None):
    for key in _REMOVED:
        event.pop(key, None)
    exception = event.get("exception") or {}
    for value in exception.get("values", []):
        for frame in (value.get("stacktrace") or {}).get("frames", []):
            frame.pop("vars", None)
    return event


def init_sentry(dsn, *, environment="", traces_sample_rate=0.0):
    if not dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn, environment=environment or None, traces_sample_rate=traces_sample_rate,
        send_default_pii=False, before_send=scrub_event,
    )
    return True
