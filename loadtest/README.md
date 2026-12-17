# Load test (written, not run)

`locustfile.py` exercises account creation and order placement — see its docstring for the exact command,
the environment it needs and how to read 409 / 429 / 503 answers. Run it against **staging only**.

Suggested order: (1) a few users to prove the script works against staging; (2) raise the `APP_THROTTLE_*`
limits on staging so the limiter does not hide the server's own limits; (3) watch the database connection
pool (`DB_POOL_MAX_SIZE`), the Daphne/ASGI worker count and `delivery_tick` while it runs; (4) restore the
limits to their production values.
