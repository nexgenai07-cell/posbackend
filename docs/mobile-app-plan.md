# Customer Mobile App (Delivery & Pickup) — Plan

Status: **All milestones written 2026-12-16; static checks run, nothing run against a database or built — see "Build status" in §11** · Planned 2026-12-16
Scope: `restaurant-mobile` (rebuild), `restaurant-backend` (new `delivery` + customer-account work), `restaurant-admin` (new Delivery modules).
`burger_web` is not changed, but it shares the new backend endpoints where noted.

> Nothing in this document has been built. Every "exists today" statement below was read from the current code
> on 2026-12-16. Every "new" item is a proposal. Items marked **VERIFY** must be checked in Milestone 0 before
> the design that depends on them is final.

---

## 1. What we are building

Today `restaurant-mobile` is a **dine-in QR app**: scan a table QR → see the menu → order for that table
(`Scan → Menu → Cart → OrderStatus`).

The new app is a **customer ordering app for delivery and pickup**. No QR scan.

| Today (QR app) | New (customer app) |
|---|---|
| Scan a table QR to start | Open the app and browse the menu; **name + phone are asked once, at the first checkout** (no sign-up screen, no OTP) |
| Backend URL hard-coded / env var | Backend base URL comes from the **build config** (`EXPO_PUBLIC_API_BASE_URL`, one EAS build profile per restaurant); **logo, name and branding come from the API** |
| Order is tied to a table session | Order is tied to a customer account and a delivery address (or pickup) |
| Location checked against the restaurant (is the guest *inside*?) | Location checked against the **delivery area** (is the address *inside what the restaurant serves*?) |
| Pay at the table via the bill | Pay in the app (online) or cash on delivery |
| Order status by table session token | Live order tracking per customer order, with push notifications |
| Reviews only via QR pay screen | Review after delivery, with restaurant reply |

The QR dine-in flow in `burger_web` and the staff POS/KDS keep working unchanged.

---

## 2. Requirements (from the owner's brief)

1. **Dynamic branding.** Each restaurant's build reads its base URL from build config; restaurant
   logo/name/colours load from the backend at runtime.
2. **Menu display** from the existing menu API.
3. **Customers can place orders.**
4. **Location must be on.** The customer's location is required to order for delivery.
5. **Delivery coverage set from the admin panel.** The owner sets the restaurant's latitude/longitude (already
   possible) and chooses **how far (in km)** the restaurant delivers. The owner can also configure **cities/areas**.
   More than one option is offered so the owner can pick what fits the business.
6. **Server checks the customer's location** against that coverage before the order is accepted.
7. **Pay in the app**, using the **existing APIs** where possible. New APIs only where needed.
8. **Reviews** from customers.
9. **Order tracking**: where is my order now?
10. **Admin panel gets several new modules.** Other parts of the backend and admin change as needed.
11. Industry-ready: secure, observable, testable, releasable to the App Store and Google Play.

---

## 3. What already exists (reused, not rebuilt)

Read from the code on 2026-12-16.

### Backend (`restaurant-backend`)

| Area | Exists | Where | How we use it |
|---|---|---|---|
| Branch branding | `logo_url`, `favicon_url`, `currency`, `timezone`, `name_en/ar`; public read at `GET /api/branches/public/` | `branches/models.py`, `branches/views.py` `PublicBranchView` | Drives dynamic logo/name. Extend with brand colour + delivery flags. |
| Branch location | `latitude`, `longitude` on `Branch`; manager-only `GET/PATCH /api/branches/active/location/` | `branches/views.py` `BranchLocationView` | The restaurant's origin point for distance checks. Already settable from admin. |
| Distance maths | `distance_meters()` (haversine) | `common/geofence.py` | Reused for km distance. |
| Public menu | `GET /api/menu/` + live menu WebSocket `ws/menu/?branch=` | `catalog/urls.py`, `realtime/consumers.py` | Menu screen. |
| Public order create | `POST /api/orders/customer/` (`PublicOrderCreateView`): takes phone + items, creates an `Order` with `source=web` when there is no table, idempotency via `CustomerOrderSubmission`, notifies cashier/owner/manager | `orders/views.py` | Reused **logic** (item validation, idempotency, staff notifications). The app gets its own authenticated entry point that calls the same services. |
| Order model | `Order`, `OrderItem` (name/price snapshots, variants), `OrderHistory` event log, status flow `open → pending_cashier → awaiting_waiter → confirmed → sent → preparing → ready → served → paid → closed / cancelled` | `orders/models.py` | History log becomes the tracking timeline. |
| Order tracking (public) | `GET /api/orders/track/` (`PublicOrderTrackView`), throttled | `orders/views.py` | Pattern reused; app version is authenticated. |
| Billing & online pay | `Bill`, Moyasar (`orders/moyasar.py`), `bills/request-pay/`, `bills/verify-online/`, webhook `payments/moyasar/webhook/`, `MoyasarPayment`, refunds | `orders/billing*.py`, `orders/refunds.py` | Online payment reused. Webhook is already the reliable source of truth. |
| Reviews | `Review` (1–5 stars, comment, `pending/approved/rejected`, moderation, one per `Bill`), public list `GET /api/reviews/public/`, guest create `POST /api/reviews/qr/` | `reviews/` | Extended, not replaced. |
| Realtime | Channels + Redis (`REDIS_URL`); consumers for staff events, public menu, table session | `realtime/` | New customer-order consumer for live tracking. |
| Customers | `Customer` is **per branch**, phone-keyed, **no login** | `customers/models.py` | See §6.1 — an account layer is new. |
| Auth | Staff JWT only (`StaffJWTAuthentication`) | `accounts/authentication.py` | Customers need their own auth. New. |
| Throttling | `ScopedRateThrottle` scopes | `config/settings.py` | New scopes for OTP, delivery-check, app orders. |
| Tax / invoices | ZATCA app, VAT returns | `zatca/`, `vat_returns/` | **VERIFY** delivery fee is invoiced correctly (§6.6). |

### Admin (`restaurant-admin`)
Pages exist for `customers`, `dashboard`, `inventory`, `kitchen`, `marketing`, `menu`, `reports`, `reviews`,
`settings`, `staff`, `tables`, `zatca`, plus `orders`, `pos`, `kds`. New modules are added beside these.

### Mobile (`restaurant-mobile`)
Expo ~57, React Native 0.86, React Navigation, `expo-location`, `expo-camera`, AsyncStorage. Screens: `Scan`,
`Menu`, `Cart`, `OrderStatus`. `src/config.ts` already reads `EXPO_PUBLIC_API_BASE_URL`.
`expo-camera` (QR scanning) is removed in the new app. Per `AGENTS.md`, **Expo has changed: read the v57 docs
before writing any mobile code.**

---

## 4. Decisions — original options (where §4A differs, §4A wins)

| # | Question | Recommendation |
|---|---|---|
| D1 | App model | **Final (§4A): one codebase, one build per restaurant**, base URL from the EAS build profile, branding from the API at runtime. |
| D2 | Which coverage modes does the owner get? | **Both**, owner picks one per branch: **(a) Radius** — "deliver within N km of the restaurant"; **(b) Cities/areas** — named areas with their own fee/min-order/ETA. Optional later: **(c) Draw-on-map polygon**. |
| D3 | How is distance measured? | **Straight-line (haversine)** for v1 — already in the codebase, fast, free, predictable. Road distance (Google/Mapbox Directions) is a later upgrade (§14). The admin UI must say "straight-line distance" so the owner is not surprised. |
| D4 | Customer login method | **Phone number + SMS OTP.** Matches how `Customer` already works (phone is the identity). No passwords for customers. |
| D5 | SMS provider | Needs a decision (cost, Saudi sender-ID registration). Plan assumes a provider behind a small interface so it can be swapped. Open. |
| D6 | Payment methods in the app | **Online (Moyasar: card/mada/STC Pay) + cash on delivery.** Apple Pay / native SDK is Phase 2. |
| D7 | Riders: staff role or separate app? | **New `rider` staff role** using the existing staff login for v1 (phone-sized screen in admin app). A dedicated rider app is Phase 3. |
| D8 | Does the owner want pickup as well as delivery? | **Yes — pickup is nearly free** (no address, no fee, no rider). Included. |
| D9 | Is location required for pickup? | Required for **delivery**. For **pickup** we only ask for it to show "nearest branch". Not blocking. |
| D10 | Scheduled orders (order for later)? | Phase 2. v1 is "as soon as possible". |

## 4A. Decisions taken (owner, 2026-12-16)

| # | Decision | What it means for the build |
|---|---|---|
| D1 | **One codebase, a separate build per restaurant.** The base URL comes from the build config file (`EXPO_PUBLIC_API_BASE_URL` / EAS build profile). **Each restaurant has its own Apple Developer and Google Play account.** | The user is never asked for a URL. Logo, name and branding still load at runtime from `/api/branches/public/`. See "App model and store accounts" below. |
| D4 / D5 | **No required SMS provider.** Verification is **optional and configurable per branch**: `verification_mode = none \| whatsapp \| sms`, chosen by the owner in the admin (v1 launches with `none`). | v1 ships with `none`. The code sits behind an interface so WhatsApp or SMS can be switched on later without redesign. See "Phone verification" below for the WhatsApp question. |
| D2 | Radius **and** cities/areas (unchanged). | |
| D6 | **Online (Moyasar) + cash on delivery. Apple Pay deferred.** | Phase 2. |
| D7 | **Rider is a new staff role.** | Existing staff login; no separate rider app in v1. |
| D8 | Pickup included (unchanged). | |
| Fee | **Fully flexible, owner chooses.** | See "Delivery fee options" below. |
| Auto-accept | **Both options exist, per branch.** | See §6.3. The owner sets it; no built-in default. |
| Cancellation | Customer may cancel **only before the cashier accepts**. If the order was paid online, the refund is **automatic**. | §6.3, §6.9. With auto-accept on, an order is accepted at once, so there is no cancel window. |
| Opening hours | Set in the admin. **Delivery hours may differ** from the restaurant's hours. | Weekly schedule with separate sets (M0 F9). No default hours. |
| Languages | Arabic + English. | RTL from day one (§8.2). |
| Accept time-out | At **half** of `cashier_accept_timeout_minutes` the **manager is alerted**; at the **full** time the order is **cancelled and refunded**. | §6.3. |
| Marketing | **Only to verified numbers.** | §6.1. |
| Scheduled orders | Phase 2. | |
| Ordering without registering | **Required.** Browsing and ordering never need a sign-up screen. | Name + phone at first checkout creates the account silently (§6.1). With verification enabled later, the first checkout also requires the OTP. |
| Online-paid orders | Reach the cashier **only after the Moyasar webhook confirms payment**. Cashier reject → **automatic refund**. Cashier accept time limit is **owner-configured**. | §6.3 and §6.5. |

### App model and store accounts (D1 detail)

**One codebase, one build per restaurant.** Each restaurant gets its own app in the stores, built from the same
source with its own build profile.

- The backend base URL comes from the **build configuration** (`EXPO_PUBLIC_API_BASE_URL`, set per EAS build
  profile / env file). The customer is **never asked** for a URL, code or link, and there is no runtime
  restaurant selection.
- The same build profile holds only what must exist *before* the API can be reached or what the stores
  require: base URL, app name, bundle ID / package name, icon, splash, URL scheme.
- **Logo, restaurant name, colours and all other branding load at runtime from the API**
  (`/api/branches/public/`), so changing them needs no new release.
- **Each restaurant has its own Apple Developer account and its own Google Play account.** The app is
  published under that restaurant's account, with that restaurant's own push credentials (APNs/FCM keys) and
  its own Moyasar account (the backend already keeps the Moyasar secret per deployment).
- **HTTPS only** for the base URL in release builds. The URL is fixed at build time, so it cannot be redirected
  by the user; the release checklist verifies it for each profile.
- Adding a restaurant = add one build profile + its store accounts. No code change.

### Phone verification (D5 detail — answer to "can we use WhatsApp without a third party?")

Short answer: **there is no free, official way to send WhatsApp messages from our own backend.**

| Option | Third party? | Verdict |
|---|---|---|
| **WhatsApp Business Platform (Cloud API, by Meta)** | Meta is the provider, so yes, but it is the *official* one. Needs a Meta business account, a verified number, and pre-approved templates. Per-message cost for OTP/confirmation templates. | Industry-correct way, available later via `verification_mode = whatsapp`. |
| Automating a normal WhatsApp number (whatsapp-web.js, Baileys, etc.) | No paid provider, but it breaks WhatsApp's terms. Numbers get banned without warning; the session breaks when WhatsApp changes. | **Not used.** Not industry-ready, and an order system must not depend on it. |
| `wa.me` click-to-chat link | No API at all | Fine as a **"Chat with the restaurant on WhatsApp"** button in the app. It is not automatic confirmation. |
| SMS (Unifonic/Taqnyat) | Yes | Alternative later, same interface. |

**So you are right that it is not a major requirement.** The plan for v1:

- `verification_mode = none`: **there is no registration step.** The customer browses the menu freely and
  can place an order straight away; at the first checkout the app asks for **name + phone** once. The
  backend then creates the account silently (§6.1) and returns a **device-bound token**, so later orders,
  history and tracking on that device need no further input.
- The existing web ordering already trusts an unverified phone number, so this is consistent with today.
- Because the phone is **not proven**, we compensate (these are real controls, not workarounds):
  - Accounts and branch customer records are **never merged or looked up by phone** in this mode (§6.1).
    Typing someone else's number cannot show you their orders; order history belongs to the device-bound
    account.
  - Cashier review is available per branch (it depends on the owner's `auto_accept_app_orders` setting; the
    system has no built-in choice) and the restaurant can **call the customer on the number given** for the
    first order.
  - COD has a cap (`cod_max_amount`); a stricter cap applies to a customer's first order.
  - Per-IP/per-device rate limits on account creation and order creation. These come from backend
    configuration; **if a required limit is empty the request is refused** (fail closed, §9).
- **Trade-off the owner accepts:** reinstalling the app or switching phones loses order history and
  addresses (there is no proof of the phone to restore them). Turning on WhatsApp/SMS verification later
  fixes this.
- Order confirmation to the customer goes by **in-app push notification** (free via Expo), not WhatsApp.

### Delivery fee options (full flexibility)

`DeliverySettings.fee_mode` (owner picks one; shown in the admin with a live example):

| Mode | Behaviour |
|---|---|
| `free` | No delivery fee |
| `flat` | One fee for every delivery |
| `per_km` | `base_fee + per_km × distance`, with optional `min_fee` / `max_fee` caps |
| `distance_tiers` | Bands, e.g. 0–3 km = 10, 3–6 km = 15, 6–10 km = 22 |
| `per_area` | Each city/area has its own fee (works with coverage mode "areas") |

Add-ons that combine with any mode: **free delivery above order amount X**, **free within Y km**,
**peak-hour surcharge** (time window + amount), and a **cashier manual override** (reason required, logged in
`OrderHistory`). Fee mode is independent of coverage mode, so e.g. "radius coverage + distance tiers" or
"areas coverage + flat fee" are both valid.

### Auto-accept (both options)

- `auto_accept_app_orders` (per branch, set by the owner): when off, every app order waits in the cashier queue.
- Optional refinement when on: `auto_accept_only_if_paid_online` — auto-accept prepaid orders, still send COD
  orders to the cashier.
- The admin can flip this at any time; it never changes orders already placed.

### Configuration rule — nothing hardcoded

Every delivery setting is **configured by the owner in the admin panel and stored in the database**. The code
contains **no built-in value or default number** for any of them:

- **Covered:** delivery radius, cities/areas, fee mode and every fee amount/tier/threshold/surcharge,
  minimum order, free-delivery limits, prep time and ETA factors, opening/delivery hours, **COD on/off,
  `cod_max_amount` and `cod_max_amount_first_order`**, auto-accept, pause toggle, verification mode.
- **Model fields have no `default=` for these** (numeric/money/time/distance fields are nullable until set).
  Migrations seed nothing.
- **Unset means "not configured", never a silent fallback.** `delivery_enabled` cannot be switched on until
  every required setting for the chosen modes is filled in; the admin shows a **setup checklist** of what is
  still empty. `check_serviceable` returns `not_configured` if something required is missing.
- **COD fails closed:** if COD is on but a required limit is empty, COD is refused rather than treated as
  unlimited.
- **Switches and modes** (on/off, `fee_mode`, `coverage_mode`, `verification_mode`) are explicit choices made
  in the admin; they are not numbers and carry no hidden value.
- **Any number in this document** (5 km, 10 SAR, 0–3 km, …) is an **illustration or a test value** the tester
  types into the admin. It is never a default in code.
- **Where non-delivery operational limits live:** OTP expiry/attempt limits and throttle rates are backend
  configuration (`settings`/env, as the existing throttle rates already are), not constants scattered in code.



---

## 5. Target architecture

```
┌──────────────────────┐        HTTPS (REST)         ┌──────────────────────────────┐
│ restaurant-mobile     │ ───────────────────────────▶ │ restaurant-backend (Django)   │
│ Expo / React Native   │ ◀─── WebSocket (tracking) ── │  accounts  customers          │
│  - name + phone       │ ◀──── Push (FCM/APNs) ────── │  catalog   orders   reviews   │
│  - menu, cart         │                              │  delivery (NEW)               │
│  - address + location │                              │  notifications (NEW)          │
│  - pay, track, review │                              └───────┬───────────┬───────────┘
└──────────────────────┘                                       │           │
                                                        Moyasar API     SMS provider
┌──────────────────────┐   existing + new REST/WS               │
│ restaurant-admin      │ ───────────────────────────────────────┘
│ Delivery modules (NEW)│   cashier / kitchen / rider screens
└──────────────────────┘
```

New Django apps (kept separate from `orders` so the large, tested billing code is not destabilised):

- **`delivery`** — coverage (zones/areas), `OrderDelivery`, rider assignment, delivery settings.
- **`notifications`** — device tokens, push sending, notification log.
- Customer account/OTP/address code lives in **`customers`** (extending the existing app).

---

## 6. Backend design

### 6.1 Customer accounts (new)

`Customer` today is **per branch** and has no login, so an app account cannot simply be a `Customer`.

- **`CustomerAccount`** (new): `phone` (normalised with the existing `normalize_phone`), `name`, `language`,
  `phone_verified_at` (empty unless the phone was proven by OTP), `created_at`, `last_login_at`, `deleted_at`.
  - **Created implicitly** by the app at the first checkout from the name + phone the customer typed; there
    is no sign-up screen. Browsing the menu needs no account.
  - **Uniqueness depends on verification.** `phone` is unique **only among accounts where
    `phone_verified_at` is set** (a conditional unique constraint). With `verification_mode = none` the phone
    is unproven, so it is **not unique**: two accounts may hold the same number. A typed phone number is never
    treated as an identity.
- **Linking the account to the branch `Customer`** (so admin reports, order history and marketing consent keep
  working). New nullable field `Customer.account` (FK to `CustomerAccount`).
  - **`verification_mode = none` — no merge by phone.** On the account's first order at a branch the backend
    **creates one branch `Customer` row for that (branch, account)** and reuses it for that account's later
    orders there (unique per branch + account). It does **not** call `find_or_create_customer(branch, phone,
    name)`, because that matches by phone. The row stores the phone and name as contact details only.
    Orders point to this `Customer` exactly as today, so every existing report that groups by `Customer`
    works unchanged.
  - **Verified modes — phone is proven.** The account links to the existing branch `Customer` matched by
    phone (the current behaviour), and `Customer.account` is set.
  - **Verified in M0 (F5):** `Customer` has a unique (branch, phone) rule and `find_or_create_customer`
    matches on the last 9 digits. A migration limits that rule to rows with no account, adds unique
    (branch, account), and makes `find_or_create_customer` ignore account rows.
- **Admin reports with duplicates.** In `none` mode the same real person on two devices becomes two
  `Customer` rows. Nothing is hidden: customer reports show **both** "customer records" and "distinct phone
  numbers" as separate, labelled figures. A read-only **"possible duplicates"** list groups rows by normalised
  phone, and the owner can run an explicit, logged **"Merge customers"** action. Merging is never automatic.
- **Marketing consent** lives on the branch `Customer` row (existing field) and is set in the app by an
  explicit, **not pre-ticked** choice at checkout/profile. Because duplicates are possible, the audience is
  built **per normalised phone number, one message per number, and a number is excluded if any row for that
  phone in that branch has opted out** (most restrictive wins), so a duplicate row can never override an
  opt-out. **Decided: marketing goes only to verified numbers.** A consent given by an app account whose phone is not
  verified never makes that number targetable; it becomes targetable when the phone is verified. Customer rows
  with no app account (POS/QR) keep the existing consent rules. *(This reading is stated here so it can be
  corrected.)*
- **`PhoneOtp`** (new, used **only** when `verification_mode` ≠ `none`, see §4A): `phone`, `code_hash` (never store the code), `expires_at` (lifetime from backend config), `attempts`,
  `consumed_at`, `ip`, `created_at`.
  - **Fail closed:** OTP needs its settings — code lifetime, verify-attempt limit, send limit per phone,
    throttle rates per phone/IP, and the provider credentials. **If any is empty, OTP requests and
    verification are refused** (`error.otpNotConfigured`). The code never substitutes a built-in number or
    "unlimited". Because verification is then required for the first checkout, a misconfiguration blocks new
    customers rather than opening an unthrottled SMS/WhatsApp sender. A system check and the admin setup
    checklist report which setting is missing.
- **`CustomerAddress`** (new): `account`, `label` (Home/Work/…), `latitude`, `longitude`, `address_line`,
  `building/floor/apartment`, `notes`, `city_area` (FK, nullable), `is_default`.
- Auth: short-lived access JWT + refresh token, **separate token type/audience** from staff tokens so a customer
  token can never pass `StaffJWTAuthentication` and vice-versa. New `CustomerJWTAuthentication`.
- Account deletion endpoint is mandatory (Apple App Store rule 5.1.1(v)). Soft-delete the account, anonymise
  personal fields, keep order rows needed for accounting/ZATCA.

### 6.2 Delivery coverage (new `delivery` app)

Settings per branch — **`DeliverySettings`** (one row per `Branch`):

| Field | Meaning |
|---|---|
| `delivery_enabled`, `pickup_enabled` | Master switches |
| `coverage_mode` | `radius` or `areas` (D2) |
| `radius_km` | Used when mode = radius |
| `fee_mode`, `flat_fee`, `base_fee`, `per_km`, `min_fee`, `max_fee`, distance tiers (child rows), `free_delivery_above`, `free_within_km`, peak-hour surcharge | Fee rules — full option list in §4A |
| `verification_mode` | `none` / `whatsapp` / `sms`, chosen by the owner — §4A |
| `auto_accept_app_orders`, `auto_accept_only_if_paid_online` | §6.3 |
| `cod_enabled`, `cod_max_amount`, `cod_max_amount_first_order` | Cash on delivery limits |
| `cashier_accept_timeout_minutes` | How long the cashier has to accept/reject an app order (§6.3). Required while `auto_accept_app_orders` is off. |
| `online_payment_window_minutes` | How long an online order may wait for payment before it is cancelled (§6.5). Required for online payment. |
| `min_order_amount` | Minimum basket for delivery |
| `est_prep_minutes`, `est_minutes_per_km` | Used to compute the ETA shown to customers |
| `accepting_orders` | Quick "pause delivery" toggle for busy periods |
| opening hours (child rows) | **Verified in M0 (F9): no hours exist today.** New weekly schedule, separate sets for the restaurant and for delivery; the app refuses delivery orders outside delivery hours |
| `delivery_fee_vat_category` | VAT category of the delivery fee line, set by the owner/accountant (§11, F1) |

**None of these fields has a default value in the model or in code** (§4A, "Configuration rule"). Each is
empty until the owner saves it in the admin panel; delivery cannot be enabled until the required ones are set.

**`DeliveryArea`** (cities/areas mode): `branch`, `name_en`, `name_ar`, `city`, `fee`, `min_order_amount`,
`eta_minutes`, `is_active`. In v1 an address belongs to an area by **the customer choosing it** (dropdown of the
owner's areas) **and** the point still being within an optional max radius; v1.1 may add polygon matching
(D2-c) so the area is derived automatically from the GPS point.

**Why not reuse `geofence_radius_m` / `attendance_radius_m` on `Branch`?** They already mean something else
(dine-in "are you inside" = 2 m default, and staff clock-in = 100 m). Overloading them would silently break
those features. New fields live on `DeliverySettings`. *(No workaround: a clean model, as per project rule.)*

**Serviceability check** — one function used everywhere (`delivery/services.py`):

```
check_serviceable(branch_or_none, lat, lng, area_id=None) -> {
  serviceable: bool, reason: "ok" | "out_of_range" | "area_not_served" | "closed" | "paused" | "delivery_disabled" | "not_configured",
  branch_id, distance_km, fee, min_order_amount, eta_minutes, area
}
```

- Validates lat/lng ranges (reuse the `_number` helper approach in `common/geofence.py`).
- Computes haversine distance to each candidate branch; picks the nearest branch that serves the point
  (multi-branch ready).
- **Run twice**: once when the customer picks/changes the address (to show fee/ETA and block early), and once
  **inside the order-creation transaction** (the only check that counts). The client result is never trusted.

**Honest limitation, stated in the UI and docs:** GPS can be spoofed and the customer may type a different
address than where they stand. The check protects the restaurant from honest mistakes and casual abuse; the
rider confirms the address at the door, and cash-on-delivery has a limit (§6.5). We do **not** claim it is
fraud-proof.

### 6.3 Orders (extend, don't fork)

- Add `OrderSource.APP = "app"` (distinguishes app orders in reports and the existing admin Orders filter,
  which already filters by `?type=` including `web`/`qr`).
- Add **`OrderDelivery`** (OneToOne to `Order`): `fulfillment` (`delivery`/`pickup`), `address snapshot`
  (line, lat, lng, notes — copied, so editing the address book later never changes a placed order),
  `distance_km`, `delivery_fee`, `area`, `rider` (FK `Staff`, null), `delivery_status`, `eta_at`,
  timestamps (`accepted_at`, `ready_at`, `picked_up_at`, `delivered_at`), `failure_reason`,
  `proof` (optional: OTP/photo, Phase 3).
- **Delivery status is separate from `Order.status`.** Adding statuses to `OrderStatus` would ripple through
  KDS, cashier review, billing and reports. Instead:

  ```
  delivery_status: placed → accepted → preparing → ready → out_for_delivery → delivered
                                   ↘ cancelled / failed (reason)
  pickup:          placed → accepted → preparing → ready_for_pickup → collected
  ```
  The customer-facing label is derived from both fields in **one** server-side function and **returned in the
  API**, so the app and admin never disagree (and nothing is computed silently in the UI).
- The kitchen flow is unchanged: items still go through `pending_cashier → … → ready`. Delivery status moves
  `preparing`/`ready` automatically from the order/item events that already exist, and `out_for_delivery` /
  `delivered` are set by the rider/cashier.
- Cashier review stays: an app order lands in the same cashier queue (`queue_order_for_cashier`), with a
  "Delivery" badge, address and fee. **Decided (§4A): both modes exist.** An app order skips the cashier queue only when the branch
  turns on `auto_accept_app_orders`.
- **Online-paid orders reach the cashier only after payment is confirmed.** An online order is created in a
  *awaiting payment* state (a `delivery_status` value, not a new `OrderStatus`). It is **not** queued for the
  cashier, not sent to the kitchen, and not announced to staff. Only the **Moyasar webhook** (the source of
  truth, §6.5) moves it to `placed` and calls `queue_order_for_cashier`. The app's own "I paid" call can
  never do this. If payment fails or the owner-configured `online_payment_window_minutes` passes, the order
  is cancelled without ever reaching the cashier. COD orders go to the cashier immediately.
- **Cashier reject → automatic refund.** When the cashier rejects an online-paid order, the system issues
  the refund itself, with no manual step: full amount, through the existing refund service, idempotent (a
  repeated reject or webhook replay refunds once). The customer is notified. If the refund call fails, the
  order is flagged for review in the admin and retried; it is never silently left charged. COD orders have
  nothing to refund.
- **Cashier accept (new action).** There is no waiter on a delivery order, so accepting is a new cashier
  action: `pending_cashier → confirmed`, then the existing kitchen dispatch (M0 F3). Rejecting uses the
  existing cancel rules.
- **Customer cancel.** A customer can cancel **only before the cashier accepts**. If the order was **paid
  online**, the same **automatic refund** as a cashier reject runs; if it was only awaiting payment, it is
  simply cancelled. After accept, the app offers "contact the restaurant" instead of a cancel button. With
  `auto_accept_app_orders` on, an order is accepted immediately, so this window does not exist.
- **Cashier accept time limit.** `cashier_accept_timeout_minutes` is set by the owner in the admin; there is
  no built-in value, and while auto-accept is off the setup checklist requires it. The server stores an
  `accept_by` time on the order and **returns it in the API**, so the admin queue and the customer app show
  the same deadline (no hidden client-side timer). At **half** of that time with no decision, the **manager is
  alerted** (staff realtime event + push, once per order). At the **full** time the order is **cancelled**, with the
  automatic refund if it was paid online, and the customer is notified.
  **Verified in M0 (F7):** there is no task queue; expiry is enforced by a periodic, idempotent management
  command run by the OS scheduler, never by anything inside a customer request.
- Every transition writes an `OrderHistory` row (already the audit/timeline mechanism).

### 6.4 Tracking

Two layers, in this order:

1. **Phase 1 – status timeline (no map):** the app shows the steps above, with times and ETA, driven by
   `OrderHistory` + `delivery_status`. Updates by **WebSocket** (`ws/app/orders/`, customer-authenticated, one
   group per account) with a **polling fallback** (every 15 s while the screen is open) and **push** when the
   app is closed.
2. **Phase 3 – live rider location on a map:** the rider app posts position every 10–15 s while an order is
   `out_for_delivery`; the backend stores only the **latest** point (`RiderLocation`), pushes it to that order's
   customer, and **stops and deletes it on delivery**. Never shared before pickup or after delivery
   (privacy). Needs the rider app + background-location permissions, which is why it is Phase 3.

### 6.5 Payments (reuse existing)

- **Online:** reuse the Moyasar integration. Today it is keyed by a **table-session token** and a table `Bill`.
  The app needs a customer-authenticated entry point on the same service layer:
  `POST /api/app/orders/<id>/pay/` (create Moyasar payment, return what the client needs) →
  customer completes payment → `POST /api/app/orders/<id>/pay/verify/` and, authoritatively, the existing
  **webhook** (`payments/moyasar/webhook/`) marks it paid. The app **never** decides an order is paid by
  itself. Only that webhook confirmation releases the order to the cashier queue (§6.3), and
  `online_payment_window_minutes` (owner-configured, no built-in value; if empty, online payment is refused)
  bounds how long an unpaid online order may wait.
  **Verified in M0 (F1, F2):** `Bill` can exist without a table but its unique rule and the "everything
  served" check need changing, and the fee must enter `order_total` and the ZATCA lines together.
- **Cash on delivery (COD):** `payment_status=unpaid`; rider/cashier records cash received (reuses the
  existing cash-tendered/change fields). Safeguards, all **configured in the admin panel with no built-in
  value**: `cod_enabled`, `cod_max_amount`, and `cod_max_amount_first_order` for a customer's first order.
  If COD is on but a required limit is empty, COD is refused (it never falls back to "unlimited").
- **Tip:** reuse the existing tip field.
- **Refunds:** reuse `orders/refunds.py`. Staff-initiated refunds stay as they are. **New:** a cashier reject
  or accept-timeout on an online-paid app order triggers a **full automatic refund** (§6.3).
  **Verified in M0 (F4):** the existing refund code only **records** refunds; nothing calls Moyasar's refund
  API. The call is new and lives in `orders/moyasar.py` (the only module that talks to Moyasar).
- **Idempotency:** order creation requires a client `request_id` (the existing `CustomerOrderSubmission`
  pattern). A double-tap or a retry on a bad network must never create two orders or two charges.
- Mobile payment UX: **v1 = Moyasar hosted payment in an in-app browser/WebView** returning to the app via a
  deep link, then verify. **Phase 2 = native SDK + Apple Pay** (needs Apple merchant setup and Moyasar
  enablement).

### 6.6 Tax / ZATCA — **VERIFY before building**

The delivery fee is a taxable supply in KSA. Milestone 0 must confirm how `Bill`/`Order` totals, VAT and the
ZATCA invoice are computed (`orders/billing.py`, `zatca/`, `vat_returns/`) and decide:
delivery fee as a **synthetic line** on the invoice (preferred; included in VAT, reports and the e-invoice)
versus a separate field. A fee shown to the customer but missing from the invoice is a compliance defect.
No delivery-order code ships until this is settled.

### 6.7 Reviews (extend)

Today: one review per paid `Bill`, via the QR pay screen, `pending` until moderated.

- Customers review **after the order is delivered/collected** from the app, authenticated (no phone re-entry).
  One review per order; link to `Order` (and `Bill` when present so the existing `OneToOne` stays valid).
- Add: separate **food rating** and **delivery rating** (optional), `owner_reply` + `replied_at` + `replied_by`,
  optional photo (Phase 2, via the existing Cloudinary helper in `common/cloudinary.py`).
- Moderation stays (`pending → approved/rejected`); approved reviews appear in `GET /api/reviews/public/`
  (already used by the website) and in the app.
- Admin can reply, and a low rating (≤2) raises an alert to the manager (reuses the realtime staff events).

### 6.8 Notifications (new `notifications` app)

- **`DeviceToken`**: account, platform, Expo/FCM token, last seen. Registered by the app after the first checkout (once the account exists) and
  permission grant; removed on logout and on delivery failure ("unregistered").
- Sent on: order accepted, preparing, ready, out for delivery, delivered, cancelled/refunded, plus
  review-request ~30 min after delivery.
- v1 uses **Expo Push Service** (simplest with Expo; it fronts FCM/APNs). Sending runs outside the request
  (background task/queue) so a slow push provider never slows order creation.
- Marketing pushes must respect the existing `Customer.marketing_consent`. Transactional pushes do not need it.

### 6.9 API surface (proposed)

Prefix `/api/app/…` keeps customer endpoints visibly separate from staff endpoints.

**Existing, reused as-is:** `GET /api/branches/public/` (extended), `GET /api/menu/`, `ws/menu/`,
`GET /api/reviews/public/`, `POST /api/payments/moyasar/webhook/`.

**New — customer (customer JWT unless marked public):**

| Method & path | Purpose |
|---|---|
| `POST /api/app/auth/register/` *(public, throttled)* | Called by the app automatically at the first checkout (no sign-up screen): name + phone → device-bound token (used when `verification_mode = none`, the v1 launch setting) |
| `POST /api/app/auth/otp/request/` *(public, throttled)* | Send OTP (only when `verification_mode` ≠ `none`) |
| `POST /api/app/auth/otp/verify/` *(public, throttled)* | Verify → access + refresh |
| `POST /api/app/auth/refresh/` | Session (there is no logout endpoint; see Milestone 1) |
| `GET/PATCH/DELETE /api/app/me/` | Profile, language, delete account |
| `GET/POST/PATCH/DELETE /api/app/addresses/` | Address book |
| `POST /api/app/delivery/check/` *(public)* | Serviceable? fee, ETA, min order, nearest branch |
| `GET /api/app/delivery/areas/` *(public)* | Areas for the picker |
| `POST /api/app/orders/` | Place order (idempotent, re-checks coverage) |
| `GET /api/app/orders/`, `GET /api/app/orders/<id>/` | History and detail **with tracking timeline and ETA** |
| `POST /api/app/orders/<id>/cancel/` | Allowed **only before the cashier accepts**; an online-paid order is **refunded automatically** (§6.3) |
| `POST /api/app/orders/<id>/pay/`, `…/pay/verify/` | Online payment |
| `POST /api/app/orders/<id>/review/` | Review after delivery |
| `POST/DELETE /api/app/devices/` | Register / remove push token |
| `ws/app/orders/` | Live updates for the signed-in customer |

**New — admin/staff (existing staff JWT):**

| Method & path | Role | Purpose |
|---|---|---|
| `GET/PATCH /api/delivery/settings/` | owner/manager | Delivery settings, radius, COD, pause |
| `CRUD /api/delivery/areas/` | owner/manager | Cities/areas |
| `GET /api/delivery/orders/` | cashier+ | Delivery board |
| `POST /api/delivery/orders/<id>/assign-rider/` | cashier/manager | Assign rider |
| `POST /api/delivery/orders/<id>/status/` | cashier/rider | Out for delivery / delivered / failed |
| `CRUD /api/delivery/riders/` | owner/manager | Rider management (or via Staff with `rider` role) |
| `POST /api/reviews/<id>/reply/` | owner/manager | Reply |
| `GET /api/delivery/reports/` | owner/manager | Delivery analytics |

Error handling follows the existing convention: errors are **codes** like `error.outOfDeliveryRange`
(`common/exceptions.py`), which the app translates (EN/AR).

---

## 7. Admin panel — new and changed modules

New navigation group **"Delivery"** in `restaurant-admin`:

1. **Delivery Settings** (owner/manager). The key screen from the brief:
   - Restaurant location: map pin that edits the existing branch latitude/longitude.
   - **Coverage mode** switch: **Radius** or **Cities/Areas**.
   - Radius: km slider/number with a **circle drawn on the map** so the owner *sees* the coverage.
   - Areas: add/edit/disable cities/areas with fee, min order and ETA each.
   - Fees, free-delivery threshold, minimum order, prep time, COD on/off, **COD max amount and first-order COD
     max**, **Pause delivery** toggle. Every value is entered here; none is pre-filled by the system.
   - **Setup checklist** listing required settings that are still empty; delivery cannot be turned on until it
     is complete.
   - **Warning banner** when `verification_mode = none` **and** `auto_accept_app_orders` is on **and**
     `auto_accept_only_if_paid_online` is off: *"Orders from unverified phone numbers, including cash on
     delivery, go straight to the kitchen with no one checking them."* It is a warning, not a block, and it
     shows on the settings screen and in the setup checklist.
   - Shows the derived values (e.g. "Customers 6.2 km away pay X, ETA Y min", computed from the owner's own
     settings) — nothing hidden.
2. **Delivery Orders board** — columns by delivery status, filters (branch, area, rider, date), assign rider,
   mark out-for-delivery / delivered / failed, COD cash reconciliation. Live via the existing staff WebSocket.
3. **Riders** — list, add (staff role `rider`), active/inactive, today's deliveries and COD cash held.
4. **App Customers** — extends the existing Customers page: account, addresses (admin view), order history,
   block/unblock, delete-request handling.
5. **Reviews** (existing page) — add reply, delivery vs food rating, low-rating alerts, filter by source=`app`.
6. **App Branding** (in Settings) — logo (exists), brand colour, welcome banner(s), contact/support phone,
   store open/closed message.
7. **Delivery Reports** — orders by area, average delivery time, on-time %, failed/cancelled reasons, COD vs
   online, fee revenue, rider performance. Added to the existing Reports and Dashboard.
8. **Notifications / Campaigns** (later) — extends the existing `marketing` module with app push.

Changes to existing screens: Orders list/detail gain a **Delivery** type, address, fee and rider; Cashier
review shows the delivery details; Dashboard gets today's delivery KPIs; Staff gains the `rider` role.

---

## 8. Mobile app design

### 8.1 Screens

```
Splash/Boot ─▶ Home (menu)        (location is asked only at delivery checkout)
                                            ├─ Item detail / variants
                                            ├─ Cart ─▶ Checkout (delivery|pickup, address, pay) ─▶ Order tracking
                                            ├─ Orders (history) ─▶ Order detail ─▶ Review
                                            ├─ Reviews (public)
                                            └─ Profile (addresses, language, delete account, logout)
Checkout asks name + phone once, at the first order (─▶ OTP only if the restaurant has enabled verification)
```

- **No restaurant selection (D1):** the base URL is fixed in the build config, so the app goes straight to
  Boot. There is no URL, code or QR screen.
- **Boot:** loads `/api/branches/public/` → logo, name, colour, `delivery_enabled`, closed/paused message.
  If the server is unreachable, show a branded retry screen (not a blank one).
- **Location is required only at delivery checkout, never for the menu.** The menu, item pages, reviews and
  pickup need no location. When the customer chooses **Delivery** and continues, a clear explainer says why
  location is needed, then the system prompt appears. If denied or switched off, **only the delivery checkout
  is blocked**, with an **Open Settings** button and the option to switch to Pickup; the rest of the app keeps
  working. (D9)
- **Checkout:** choose Delivery/Pickup; address from the address book or current location (map pin that the
  customer can nudge); **the server's `check` response is displayed** (distance, fee, min order, ETA, or the
  reason it is out of range). Totals show subtotal, delivery fee, VAT, tip, total — each as returned by the
  backend. The app does **not** recompute money.
- **Tracking:** step timeline, ETA, rider name/phone once assigned, call/WhatsApp support button; map in
  Phase 3.
- **Menu:** reuse `GET /api/menu/`; live updates via `ws/menu/`; images via the existing Cloudinary URLs.

### 8.2 Technical choices

- Keep **Expo + React Navigation** (already in the project). Remove `expo-camera`/QR code and the table
  session code.
- **Per-restaurant build profiles** (EAS): each profile sets `EXPO_PUBLIC_API_BASE_URL`, app name, bundle
  ID/package name, icon, splash and URL scheme. The app has no code path that accepts a different URL at runtime.
- **Tokens in `expo-secure-store`**, not AsyncStorage (AsyncStorage is plain-text on device).
- `expo-location` (foreground only in v1), `expo-notifications`, a maps library for address pinning
  (**VERIFY** current Expo 57-compatible choice in the v57 docs: `react-native-maps` vs `expo-maps`).
- **Arabic + English with RTL** from day one (the whole backend is bilingual: `name_en/name_ar`). Retrofitting
  RTL later is expensive.
- API layer: a single typed client (base URL from config, auth header, refresh-on-401, error-code → message),
  replacing the current per-file `fetch` calls.
- State: React Query (server state, caching, retries) + the existing context pattern for cart.
- Crash/error reporting (Sentry) and basic analytics events (order placed, payment failed, out-of-range).
- Accessibility: dynamic font sizes, contrast, screen-reader labels.

---

## 9. Security & privacy

| Risk | Control |
|---|---|
| Unverified phone numbers (verification off) | No merge/lookup by phone and no unique phone (§6.1); device-bound tokens; optional cashier review; first-order call-back; COD caps; account/order rate limits that **fail closed when unset** (§4A) |
| Unverified phone + auto-accept on + auto-accept not limited to paid-online (COD orders unchecked) | Admin shows a warning (§7); the owner chooses; cashier review remains available |
| Online order reaching the cashier or kitchen unpaid | Released only by the Moyasar webhook (§6.3); the app's own "paid" signal is ignored; unpaid orders expire after the owner-set window |
| Customer charged for a rejected or timed-out order | Automatic, idempotent full refund; failures flagged in admin and retried, never silent (§6.3) |
| Wrong or insecure base URL in a build | URL comes only from the build profile; HTTPS enforced in release builds; release checklist verifies each profile (§4A) |
| OTP abuse / SMS pumping (costly, only if OTP is enabled) | Throttle per phone **and** per IP; send limit, code expiry and verify-attempt limit come from backend configuration, not code constants; **if any of them is empty, OTP is refused (fail closed)**; hashed codes; alert on spikes |
| Customer token used on staff APIs (or reverse) | Separate token audience + authentication class; tests prove cross-use fails |
| Fake location | Server-side check inside the transaction; address snapshot; rider confirms; COD limits; documented limitation (§6.2) |
| Double orders / double charges | Required idempotency key; webhook as source of truth for payment |
| Price/fee tampering | Server computes every amount; client sends only items, quantities, address, method |
| IDOR (reading another customer's order) | Every `/api/app/orders/<id>/` query is scoped to `request.account` |
| PII (phone, address, GPS) | HTTPS only; no PII in logs/push payloads; retention policy; account deletion; KSA PDPL-aligned privacy policy |
| Rider location leak | Shared only during `out_for_delivery`, deleted after delivery |
| Store review rules | In-app account deletion, location-permission purpose strings, privacy policy URL, no QR-only dependency |
| Secrets | Moyasar secret/webhook secret stay backend-only (as today); the app only receives the publishable key |

---

## 10. Non-functional requirements

- **Performance:** menu < 1.5 s on 4G (cache + image sizing); order creation p95 < 800 ms server-side.
- **Reliability:** order creation is atomic and idempotent; webhook retries safe; push failures never fail an
  order.
- **Scale target v1:** a few hundred concurrent app users per restaurant. Requires `REDIS_URL` set in
  production (the in-memory channel layer in `config/settings.py` does not work across workers).
- **Observability:** structured logs with `order_id`/`account_id` (no PII), Sentry for backend and app,
  alert on payment-verification failures and OTP spikes.
- **Offline/poor network:** cart persists; clear retry UX; order submission is safe to retry.
- **Localisation:** AR/EN, RTL, SAR currency from `Branch.currency`, timezone from `Branch.timezone`.

---

## 11. Phased delivery

Rule for every milestone: **you run the commands**, I give the exact commands and the expected result.

### Build status — 2026-12-16 (second pass)

All milestones are written. **Nothing that touches a database or builds the apps has been run** (`migrate`, `test`,
`npm run build`, an EAS build, an actual order). What *was* run, on a throw-away SQLite file so no real database
was touched: `python -m compileall`, `python manage.py check`, `python manage.py makemigrations` (to write the
migration files in a valid order) and `makemigrations --check` ("No changes detected"), admin `npx tsc --noEmit`,
mobile `npx tsc --noEmit`.

| Milestone | State |
|---|---|
| M0 verification | Done; vendor items re-checked against their docs this pass (see the list below) |
| M1 backend foundations | Written |
| M2 admin Delivery Settings | Written, **with** the map (drag pin, radius circle, "straight-line distance") |
| M3a money / M3b orders | Written |
| M4 mobile MVP | Written, **with** the map pin (starts at GPS, draggable) |
| M5 admin board, riders, reviews, reports | Written: board, riders, reply, **App customers page, delivery reports, dashboard KPIs, App Branding** |
| M6 push, reviews, polish | Written: push, reviews, **review-request push and low-rating alert (both off until the owner sets a number)** |
| M7 hardening and release | **Sentry** (backend + mobile, personal data stripped), **load-test script**, **privacy-policy draft**, **store checklist**, per-restaurant build profiles. Not done: running the load test, store listings, an EAS build |

**Result of the type checks**
- Backend `compileall`: clean. `manage.py check`: clean (one warning that SQLite ignores a PostgreSQL-only constraint option; harmless on PostgreSQL).
- Mobile `tsc --noEmit`: **clean (exit 0)**.
- Admin `tsc --noEmit -p tsconfig.app.json`: **2 errors, neither from this work** — `OrdersPage.tsx(161)` and `OrderDetailsPage.tsx(70)` read `LoginChoices.staff`, which your uncommitted login rework in `src/lib/api/auth.ts` removed. I left that file's design alone.
- This pass also had to add the new i18n namespaces (`delivery`, `appCustomers`) to `src/lib/i18n/types.ts`, and the new Branch fields to `src/lib/api/auth.ts` and `src/mocks/branch.ts` (small additive edits in a file you have modified).
- The project's venv was missing `reportlab`, `arabic-reshaper`, `python-bidi` (all in `requirements.txt`); I installed them, plus `sentry-sdk`, into `venv` so `check` could run. On the mobile side `npx expo install` added `react-native-maps`, `@sentry/react-native`, `expo-secure-store`, `expo-notifications`, `expo-constants`, `react-native-webview`; on the admin `npm install` added `leaflet`, `react-leaflet`, `@types/leaflet`. `package.json`/lock files changed accordingly.

#### The commands, in order (you run these)

**1. Back up first.** PostgreSQL/Neon: `pg_dump "<your DATABASE_URL>" -Fc -f backup-2026-12-16.dump` (or take a Neon branch/snapshot). SQLite: copy `db.sqlite3`.
Expected: a non-empty file. **Do the first run on a copy of the database** — two migrations change unique rules on `Bill` and `Customer`.

**2. Backend dependencies**
```
cd restaurant-backend
venv\Scripts\python.exe -m pip install -r requirements.txt
```
Expected: installs finish; `sentry-sdk` is the only new line in `requirements.txt`.

**3. `.env`** — see the table below.

**4. Migrations (already written, in this order — Django resolves it from their dependencies)**
```
venv\Scripts\python.exe manage.py makemigrations --check --dry-run
venv\Scripts\python.exe manage.py migrate
```
Expected: the first says `No changes detected`; `migrate` applies, in this order: `accounts.0011`, `branches.0008`, `orders.0019`, `delivery.0001`, `customers.0003`, `customers.0004`, `notifications.0001`, `reviews.0002`, each `OK`.
(`customers.0004` is separate on purpose: `customers → delivery → orders → customers` would otherwise be a circular dependency.)

**5. Tests — new first, then the whole suite**
```
venv\Scripts\python.exe manage.py test delivery customers common.test_sentry
venv\Scripts\python.exe manage.py test
```
Expected: `OK` for both. The second run is the one that matters for dine-in/POS/QR: it re-runs every existing order, billing, ZATCA, reports, marketing and customer test against the changed code. If something fails there, send me the output — that is a regression I must fix.

**6. Admin**
```
cd restaurant-admin
npm install
npx tsc --noEmit -p tsconfig.app.json
npm run build
```
Expected: `tsc` shows only the 2 errors above (until your login rework is finished); the build follows `tsc -b`, so it will stop at them too — finish or fix that first.

**7. Mobile**
```
cd restaurant-mobile
npx expo install react-native-maps @sentry/react-native expo-secure-store expo-notifications expo-constants react-native-webview
npx tsc --noEmit
npx expo-doctor
```
Expected: `tsc` exits 0; `expo-doctor` may list `expo-camera` / `expo-audio` as unused — remove them with `npm uninstall expo-camera expo-audio`.
Then, per restaurant: copy the `example-restaurant` profile in `eas.json`, fill every `REPLACE`, and `eas build --profile <name>`.

**8. Scheduler — `delivery_tick` every minute (Windows Task Scheduler)**
Either `schtasks /Create /SC MINUTE /MO 1 /TN "restaurant-delivery-tick" /TR "C:\Users\momina\Documents\GitHub\Nexgen-projects\restaurant-backend\delivery\delivery_tick.bat" /RU SYSTEM`
or the Task Scheduler window: *Create Task* → Triggers: *Daily*, *Repeat task every 1 minute*, *for a duration of: Indefinitely* → Actions: *Start a program* = that `.bat` → *Run whether user is logged on or not*.
Expected: `delivery_tick.log` next to `manage.py` gains one line a minute, like `alerted=0 timed_out=0 payment_expired=0 late_payment_refunds=0 refund_retries=0 review_requests=0`; Delivery Settings shows "Timers last ran …" and no "past their deadline" warning. On Linux use cron: `* * * * * cd /path/to/restaurant-backend && venv/bin/python manage.py delivery_tick >> delivery_tick.log 2>&1`.

**9. A staging walk-through** (before real customers): fill the Delivery Settings checklist → place a cash order and an online order from a phone → accept, assign a rider, deliver → review → reply; then cancel before accept, reject a paid order and confirm the refund.

#### `.env` — backend

| Setting | Needed for | If empty |
|---|---|---|
| `APP_THROTTLE_REGISTER`, `_REFRESH`, `_OTP_REQUEST`, `_OTP_VERIFY`, `_DELIVERY_CHECK`, `_ORDER`, `_ORDER_PAY` (DRF rates like `30/hour`) | every customer-app endpoint | that endpoint answers 503 `throttleNotConfigured` (on purpose) |
| `OTP_CODE_TTL_SECONDS`, `OTP_MAX_VERIFY_ATTEMPTS`, `OTP_MAX_SENDS`, `OTP_SEND_WINDOW_SECONDS`, `WHATSAPP_OTP_TEMPLATE_NAME`, `WHATSAPP_OTP_TEMPLATE_LANGUAGE` (+ existing `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`) | only if a restaurant turns phone verification on | OTP is refused; the Delivery Settings checklist lists what is missing |
| `MOYASAR_SECRET_KEY`, `MOYASAR_PUBLISHABLE_KEY`, `MOYASAR_WEBHOOK_SECRET` (existing) | online payment and refunds | online payment is unavailable |
| `REDIS_URL` (existing) | live order updates across workers — **required in production** | in-memory channel layer: updates only reach the same process |
| `EXPO_PUSH_URL` (defaults to Expo's public endpoint), `EXPO_ACCESS_TOKEN` | push; the token only if Expo push security is on | blank `EXPO_PUSH_URL` switches push off |
| `SENTRY_DSN`, `SENTRY_ENVIRONMENT`, `SENTRY_TRACES_SAMPLE_RATE` | error reporting | Sentry is off (and `SENTRY_TRACES_SAMPLE_RATE` defaults to 0 = no traces) |
| `CUSTOMER_ACCESS_MINUTES`, `CUSTOMER_REFRESH_DAYS` | token lifetimes | built-in operational defaults (60 minutes / 90 days — not delivery settings) |

#### Build profile (mobile) — per restaurant, in `eas.json`
`APP_NAME`, `APP_SLUG`, `APP_SCHEME`, `IOS_BUNDLE_ID`, `ANDROID_PACKAGE`, `EAS_PROJECT_ID`, `EXPO_PUBLIC_API_BASE_URL` (https), `EXPO_PUBLIC_MOYASAR_FORM_JS`, `EXPO_PUBLIC_MOYASAR_FORM_CSS`, `EXPO_PUBLIC_MOYASAR_METHODS`; optional `GOOGLE_MAPS_ANDROID_KEY`, `GOOGLE_MAPS_IOS_KEY`, `NOTIFICATION_ICON`, `EXPO_PUBLIC_ORDER_POLL_MS`, `EXPO_PUBLIC_SENTRY_DSN`, `EXPO_PUBLIC_SENTRY_ENVIRONMENT`, `EXPO_PUBLIC_SENTRY_TRACES_SAMPLE_RATE`, `SENTRY_ORG`, `SENTRY_PROJECT` (+ `SENTRY_AUTH_TOKEN` as an EAS secret). The support phone, banner, colour and closed message are **not** build settings any more: the owner sets them in Settings → App branding.
Admin (optional): `VITE_MAP_TILE_URL`, `VITE_MAP_ATTRIBUTION` — otherwise OpenStreetMap's public tiles are used (fine for one owner setting a location; use a tile service if it is used heavily).

#### What was checked against documentation, and what was not

**Verified from the vendors' documentation on 2026-12-16** (pages read; the code was corrected where it differed)
- *Expo SDK 57:* `expo-notifications` — handler fields `shouldShowBanner/shouldShowList/shouldPlaySound/shouldSetBadge` (as used), `getPermissionsAsync().granted`, `getExpoPushTokenAsync({ projectId })`, `addNotificationResponseReceivedListener`; **its Android `icon` must be a 96×96 all-white PNG — the colour app icon I had used would be a blank square, so the icon is now only used when the profile supplies one.** `expo-secure-store` — `get/set/deleteItemAsync`, allowed key characters. `expo-location` — `requestForegroundPermissionsAsync`, `Accuracy.Balanced`, plugin option `locationWhenInUsePermission`. `react-native-webview` — installed with `expo install`, `originWhitelist`, inline-HTML `source`. Maps — SDK 57 documents **`react-native-maps`** (with Google keys through its config plugin, from `app.config`); its `Marker draggable/onDragEnd`, `MapView onPress/initialRegion/animateToRegion` and `Circle radius (meters)` are the ones used.
- *Moyasar:* refund is `POST https://api.moyasar.com/v1/payments/{id}/refund` with the **secret** key, **no body = full refund**, an integer `amount` for a partial one, and the payment's status becomes `refunded`. `Moyasar.init` options `element, amount (minimum 100 halalas = 1.00), currency, description, publishable_api_key, callback_url (required), methods, supported_networks, metadata`; after payment the customer is sent to `callback_url?id=<payment id>` (**only `id` is documented**, which is all the app reads). Webhook events `payment_paid / payment_failed / payment_refunded …`, `secret_token` is a field **in the JSON body** (as the existing code assumes), retries on any non-2xx.
- *Meta WhatsApp:* an authentication template is sent with a `body` parameter holding the code **and** a `button` component (`sub_type: "url"`, `index: "0"`) repeating it — as `customers/otp.py` does. Template creation rules (fixed text, `OTP` button, optional expiry footer) read.
- *Sentry:* Python SDK ≥ 2.70 (pinned in `requirements.txt`), React Native `Sentry.init` / `Sentry.wrap`, the Expo plugin entry and `SENTRY_AUTH_TOKEN` for source maps.

**Not verified — the doc could not be reached or does not say; marked VERIFY (also in §14)**
1. **Moyasar form CDN URLs** (`https://cdn.moyasar.com/mpf/1.15.0/moyasar.js` / `.css`, now the sample values in `eas.json`): taken from a search-result summary; the docs page's own `<script>` tags were stripped when fetched. Confirm on Moyasar's page before a build.
2. **Moyasar refund response body, any refund fee, and how long a refund takes to reach the customer:** not documented where I could read.
3. **WebView on Android + inline HTML:** the docs say `onShouldStartLoadWithRequest` is *not called on the first load* on Android and do not say how it behaves for `source={{ html }}` — the 3-D Secure return must be tried on a real Android phone. If it fails, the fallback is to host the payment page on the backend.
4. **Sentry React Native `beforeSend`:** not on the page I could read (it is a standard Sentry option); the backend uses `before_send` plus `send_default_pii=False`.
5. **WhatsApp authentication template — the exact approved shape and language codes** depend on the restaurant's own Meta account; check after approval.
6. **Per-language (Arabic) iOS permission text**, **Apple/Google store policy details**, and **Expo localisation of Info.plist strings:** not read; the store checklist marks these.

**Still not done / known gaps**
- The load test and the privacy policy exist but are **drafts/scripts**: the policy needs legal review and each restaurant's details; the load test has never been run.
- The customer-spend line of the "repeat customers" report still counts items only (delivery fees are not in it).
- The app-customers list shows the newest 200 (no paging controls); the admin Orders list can filter by "app" but has no delivery-specific detail view.
- Rider live location on a map, Apple Pay, scheduled orders, SMS (no provider is wired), a separate rider app: later phases, as planned.
- Nobody has built the apps with EAS or opened them on a phone.

### Milestone 0 — Verification spike (no feature code) — **code reading done; results below**
Resolve every **VERIFY**: delivery fee in billing/VAT/ZATCA; `Bill` for table-less orders; branch opening
hours; Expo 57 maps and notifications APIs; Moyasar mobile options; optional OTP channel (WhatsApp Cloud API vs SMS) for later; whether `Customer` has a unique (branch, phone) rule or code that relies on phone-merging (§6.1); whether the refund service refunds through Moyasar automatically and idempotently (§6.5); what scheduler exists for timed jobs (§6.3); decisions D1–D10.
*Deliverable:* this document updated with answers. *Exit:* all decisions marked final.

### Milestone 0 results (code read 2026-12-16)

Read only; nothing was changed or run. Each finding is tagged F1–F10 and is referred to from the sections
above. **Not checked in this pass** (they need the vendors' documentation, not the repo): Expo 57
maps/notifications APIs, Moyasar's mobile SDK, and Moyasar's refund API details.

**F1 — Delivery fee, billing and ZATCA (the first check)**
- An order's total today is `Σ price_snapshot × quantity` of its non-voided items (`orders/billing.py`
  `order_total`). There is no service charge, delivery charge or fee anywhere. The tip is separate, on `Payment`.
- The ZATCA invoice is built from the same items only (`zatca/pos.py` `_sale_for`), prices VAT-inclusive,
  with the VAT split exact to the halala (`zatca/vat.py`). A line can carry a VAT category (`SaleLine.category`),
  so a fee line is technically possible.
- Online payment is checked against `amount_outstanding` (= `order_total` − paid). A fee that is charged but not
  in `order_total` would be flagged `needs_review` by the Moyasar check, and a fee missing from the invoice is a
  compliance defect. **So the fee must enter all of these together.**
- **Decision:** the fee is a **separate `delivery_fee` field on `OrderDelivery`, not an `OrderItem`.** An
  `OrderItem` needs a `Product`, would print on kitchen tickets, count in product sales and stock, and would
  block "everything served". The fee goes through **one helper that returns an order's charge lines (items +
  fee)**, used everywhere a total is computed.
- **Every place that computes an order total and must use that helper:** `orders/billing.py` `order_total`;
  `orders/views.py` (`_order_total`/line 182, cancel dialog and cancel, lines 617 and 643, till payment line
  959); `orders/serializers.py` (lines 282 and 474); `reports/views.py` order-level totals (lines 152, 1036,
  1124 and the customer spend at 423); `zatca/pos.py` `_sale_for` (add a `"{order}-delivery"` sale line and a
  receipt item). Per-product revenue in reports (lines 240, 295, 588, 818) must **not** include the fee.
- Credit notes are built from the **invoice's stored `sale_lines` snapshot** (`_credit`), so once the fee is in
  the invoice a cancelled order credits it automatically. Partial refunds are item-based (`refunds.py`), so the
  fee is refunded only when the whole order is cancelled (v1).
- **Still open (not a code question):** the fee's **VAT category** (standard / zero / exempt) is an accounting
  decision. It becomes an admin setting, `delivery_fee_vat_category`, with no built-in value.
- Receipts and the orders list branch on `Order.source` (`pos`/`qr`/`web`); `app` must be added to
  `zatca/pos.py` `_order_type` and the `?type=` filter in `orders/views.py`.

**F2 — Bill and payment for table-less orders: the existing path does not fit**
- `Bill` has a unique rule, `one_open_bill_per_table_customer` (table + customer, NULLs treated as equal). With
  no table, a customer could have only **one open delivery bill at a time**, and staff takeaway would collide
  with it. **Fix: one bill per delivery order, and the rule is limited to rows that have a table**
  (a migration on a financial table: needs its own tests).
- `request_payment` and `is_ready_to_pay` require **everything served** first. Prepaying online needs a new
  `request_prepayment` that sets `pay_requested` without that check. `_record_moyasar_payment` then works
  unchanged because it only needs `PAY_REQUESTED` + `metadata.bill_id` + `payment_request_at`.
- `mark_bill_paid` already copes with an unserved order: it writes the `Payment` row and sets
  `payment_status = paid` without moving the order status (only `served → paid` is a status change). The
  invoice is issued at payment time because `_is_settled` looks at `payment_status`. **Prepay therefore works
  once the two points above are fixed.**
- A bill is closed through table release (`release_table`). A delivery bill needs its own close step when the
  order is delivered or cancelled.
- COD: `OrderPaymentsView` requires `order.status == served` and `IsCashierStaff`, so a **rider cannot record
  cash today.** The logic is moved into a service and a rider-permitted endpoint calls it.
- The customer-facing bill endpoints are keyed by the **table's session token** (`BillBySessionView`,
  `_customer_bill(table, phone)`). The app gets its own endpoints on the same service layer.

**F3 — Cashier "accept" does not exist as such**
- `CashierReviewView` moves `pending_cashier → awaiting_waiter`; then a **waiter** confirms
  (`→ confirmed`) and `_dispatch_confirmed_order` sends it to the kitchen. A delivery order has no waiter, and
  `ALLOWED_ORDER_TRANSITIONS` has no `pending_cashier → confirmed`.
- **Decision:** a new **cashier accept** action for app orders, adding that one transition to the workflow map
  and then calling the existing `_dispatch_confirmed_order`. The waiter flow stays exactly as it is
  (existing tests must prove it).
- **Reject = cancel.** `CancelOrderView` already lets a cashier cancel before the kitchen (`pending_cashier`
  is in `_BEFORE_KITCHEN`) and issues the ZATCA credit note. But it only **records** the money as owed
  (`refunded_amount = paid`); **no money moves.** That is F4.

**F4 — Refunds do not touch Moyasar**
- `orders/moyasar.py` only fetches a payment and checks the webhook secret. There is **no refund call
  anywhere**; `refunds.py` records an `OrderRefund` and issues the credit note.
- The automatic refund is therefore **new work**: `refund_payment()` in `orders/moyasar.py`, a new
  `MoyasarRefund` record (payment, amount, status, idempotency key unique, error), a retry, and a clear
  `refund_status`. Because `refunded_amount` is set at cancel time to mean "owed", the UI must show
  "refund pending" until Moyasar confirms; it never says "refunded" on the strength of that field alone.

**F5 — `Customer` has a unique rule that blocks the plan as written**
- `Customer` has `UniqueConstraint(branch, phone)` (`unique_phone_per_branch`), and `find_or_create_customer`
  matches on the **last 9 digits**, soft-deleted rows included.
- **Migration:** unique (branch, phone) **only where `account` is empty** (POS/QR customers keep today's rule);
  unique (branch, account) where `account` is set. `find_or_create_customer` is changed to consider only rows
  with no account, so POS/QR can never merge into an app row.
- Marketing (`marketing/services.py` `audience_queryset`) reads `Customer` rows, so the per-phone dedupe, the
  opt-out rule and the verified-only rule (§6.1) go there.

**F6 — WhatsApp sending already exists**
- `marketing/senders.py` has a working WhatsApp Cloud API sender (template messages; env
  `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, template name/language). `verification_mode = whatsapp`
  reuses that setup. It needs an **authentication-type template** (the existing one is a marketing
  template with one text parameter) and a separate send method.

**F7 — Scheduling: no task queue, by design**
- The repo deliberately has no Celery (`docs/backend-plan.md`). Timed work is a **management command run by
  the OS scheduler** (`zatca_retry_queue`, every 5 minutes through Windows Task Scheduler).
- Timeouts, payment-window expiry and refund retries therefore become **one command** (e.g. `delivery_tick`)
  run every minute. Accuracy is one scheduler interval. The admin shows the last run time and **warns when it
  is stale**, because if the scheduler stops, timeouts silently stop firing. Adding the scheduled task is a
  deployment checklist item.

**F8 — Throttling cannot fail closed by itself**
- In DRF's `ScopedRateThrottle`, a missing scope raises `ImproperlyConfigured` (a 500), and a rate of `None`
  means **no throttling** (`rest_framework/throttling.py`). Neither is a clean "refuse". OTP, account-creation
  and order endpoints use a small custom throttle class that **denies** when its rate is empty. Existing rates
  live in `config/settings.py`, so that is where these come from.

**F9 — Opening hours do not exist**
- No hours field on `Branch` or any model searched (`branches`, `catalog`, `tables`, `accounts`). New: a weekly
  schedule per branch, **separate sets for the restaurant and for delivery**, several intervals per day,
  overnight intervals (e.g. evening to after midnight), closed days, in `Branch.timezone`. Entered in the admin;
  no default hours. `check_serviceable` returns `closed` outside them.

**F10 — Reports**
- Totals paid come from `Payment.amount` (so the fee flows in once `order_total` includes it), but order-level
  "report totals" are recomputed from items and would disagree with payments until updated (F1 list).

**What this changes in the milestones**
- **M1** gains the `Customer` migration (F5) and the fail-closed throttle class (F8).
- **M3 is split.** **M3a — money:** fee helper and every total/ZATCA touchpoint (F1), `Bill` rule and
  prepayment (F2), tests proving existing dine-in totals, invoices and bills are unchanged. **M3b — orders:**
  accept action (F3), Moyasar refund (F4), `delivery_tick` (F7), COD for riders, tracking. M3a goes first
  because it edits financial code used by dine-in today.
- **M2** adds the opening-hours editor (F9); **M5** adds the scheduler-heartbeat warning (F7).

### Milestone 1 — Backend foundations — **code written 2026-12-16, not yet run**

**What was built**
- New app `delivery`: `DeliverySettings` (every field empty until the owner fills it), `DeliveryArea`,
  `DistanceTier`, `PeakSurcharge`, `OpeningInterval`; `services.py` with the setup checklist
  (`delivery_missing` / `pickup_missing`), opening hours, the five fee modes with their add-ons, ETA and
  `check_serviceable`; owner/manager API under `/api/delivery/`; public `POST /api/app/delivery/check/` and
  `GET /api/app/delivery/areas/`.
- `customers`: `CustomerAccount`, `CustomerAddress`, `PhoneOtp`; `Customer.account` and the changed unique rules
  (F5); `customer_for_account`, `delete_account`; customer tokens kept apart from staff tokens; OTP with a
  WhatsApp sender; `/api/app/auth/{register,otp/request,otp/verify,refresh}/`, `/api/app/me/`,
  `/api/app/addresses/`.
- `common/throttling.py`: `FailClosedScopedRateThrottle` (F8). `marketing/services.py`: verified-only and
  one-message-per-phone rules (§6.1). `branches`: `brand_color` and a `delivery` block on the public branch.
- Tests: `delivery/tests.py`, `customers/test_app.py`.

**Differences from the text above (decided while building)**
- There is **no logout endpoint**. Tokens live only in the phone's secure storage and the server has no token
  blacklist (staff tokens work the same way); deleting the account is the server-side revocation, after which
  its tokens and refresh stop working. "Device-bound" therefore means "held only on that device"; there is no
  server-side device check in v1.
- `register` can create two accounts if the app retries after a network failure; the orphan is harmless
  (an unverified account with no orders).
- The SMS channel has no provider, so `verification_mode = sms` is always refused (`otp.SMS_PROVIDER`
  appears in the setup checklist).
- Tier bands must cover the whole radius (or each area's `max_distance_km`), otherwise the checklist reports
  `tiers.coverage`; overlap checking for opening intervals compares times within one day only.

**.env entries the operator must add before the endpoints answer** (empty means refused, by design):
`APP_THROTTLE_REGISTER`, `APP_THROTTLE_REFRESH`, `APP_THROTTLE_OTP_REQUEST`, `APP_THROTTLE_OTP_VERIFY`,
`APP_THROTTLE_DELIVERY_CHECK` (DRF rate strings, e.g. `20/hour`); only if OTP is used: `OTP_CODE_TTL_SECONDS`,
`OTP_MAX_VERIFY_ATTEMPTS`, `OTP_MAX_SENDS`, `OTP_SEND_WINDOW_SECONDS`, `WHATSAPP_OTP_TEMPLATE_NAME`,
`WHATSAPP_OTP_TEMPLATE_LANGUAGE` (plus the existing `WHATSAPP_PHONE_NUMBER_ID` / `WHATSAPP_ACCESS_TOKEN`).
Optional: `CUSTOMER_ACCESS_MINUTES`, `CUSTOMER_REFRESH_DAYS`.

### Milestone 1 — Backend foundations (original scope)
Customer account (created implicitly at first checkout; OTP optional; no phone-merge, §6.1) + JWT; address book; `DeliverySettings` + `DeliveryArea`; `check_serviceable`;
`/api/app/delivery/check/`, extended `/api/branches/public/`.
*Verify:*
```
python manage.py makemigrations customers delivery
python manage.py migrate
python manage.py test customers delivery
```
Expected: migrations apply cleanly; tests pass, including: inside/outside radius, boundary point, invalid
lat/lng, disabled/paused branch, unset ("not configured") settings, COD refused when a limit is empty, OTP expiry/attempt limits (when enabled), customer token rejected on staff endpoints.

### Milestone 2 — Admin: Delivery Settings
Settings screen with map + radius circle + areas CRUD. *Verify:* the tester enters a radius in the admin (e.g. 5 km — a test value, not a default); a point 4 km
away is serviceable, 6 km is not (checked via the check endpoint); a manager can edit, a waiter cannot.

### Milestone 3 — Orders, payment, tracking (backend)
`OrderSource.APP`, `OrderDelivery`, `POST /api/app/orders/` (coverage re-check, idempotency), delivery status
transitions, COD, Moyasar pay/verify, tracking endpoint + WebSocket, history timeline, cashier queue badge.
*Verify:* `python manage.py test orders delivery` — including double-submit creates one order, out-of-range
order rejected, paid only after webhook, online order absent from the cashier queue until the webhook,
cashier reject refunds once (and again-safe on replay), accept timeout cancels and refunds, empty OTP/throttle
settings refuse, cross-account order read blocked, ZATCA invoice contains fee.

### Milestone 4 — Mobile MVP
New navigation, branding boot, name + phone asked at first checkout (no sign-up screen; OTP only if enabled), location gate, menu, cart, checkout (server check displayed), pay,
order history and timeline tracking. Remove QR. *Verify (on device):* fresh install → first checkout (name + phone) → order inside
range succeeds; same order from out-of-range address is refused with the reason; payment success/failure
paths; kill the app mid-payment and reopen.

### Milestone 5 — Admin: delivery board, riders, reviews
Delivery Orders board, rider role + assignment + status updates, review reply, delivery reports, dashboard KPIs.
*Verify:* an app order appears live on the board, moves through every status, and the customer app updates
without refresh.

### Milestone 6 — Push, reviews, polish
Device tokens, push on every status, review flow + reply, Arabic/RTL pass, accessibility, empty/error states.

### Milestone 7 — Hardening & release
Throttle tuning, load test on order creation and OTP, security review (`/security-review`), Sentry, one EAS build
profile per restaurant, store listings under **each restaurant's own Apple Developer and Google Play account**, privacy policy, staged rollout (TestFlight / internal track → 10% → 100%).

### Phase 2 (after launch)
Apple Pay / native Moyasar SDK, scheduled orders, coupons/promotions, favourites and re-order, review photos,
polygon coverage, road-distance ETA.

### Phase 3
Rider app with live map tracking, proof of delivery (OTP/photo), loyalty.

---

## 12. Testing strategy

- **Backend:** Django tests per milestone (the repo already has `orders/test_*.py` patterns). Coverage
  boundaries, idempotency, permissions/IDOR, webhook replay, OTP limits, concurrency on order creation.
- **Admin:** component tests for the settings form and board; manual check of the radius circle vs the API.
- **Mobile:** unit tests for the API client and error mapping; device matrix (low-end Android, small iPhone,
  tablet); RTL screenshots; location permission states (granted, denied, "while using", services off);
  poor-network and kill-app-during-payment scenarios.
- **End-to-end checklist** run before each release: order → cashier accept → kitchen → rider → delivered →
  review → reply, on real devices against staging.

---

## 13. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Delivery fee not in ZATCA invoice | Compliance | M0 spike; no delivery code before settled |
| WhatsApp/SMS cost or approval delays (only if verification is enabled later) | Delays that option only | v1 launches with verification off |
| One build and store listing per restaurant multiplies release work | Slower releases | Single codebase; per-restaurant EAS profile; scripted, checklist-driven release |
| Straight-line distance vs real road distance | Owner/customer disputes | Label it clearly; Phase 2 road distance |
| GPS spoofing / wrong address | Failed deliveries, COD loss | §6.2 limits, COD cap, rider confirmation |
| Apple/Google review rejection | Delay | Account deletion, purpose strings, privacy policy done up front |
| Payment edge cases (user leaves mid-pay) | Lost/duplicate orders | Webhook-driven status, idempotency, reconcile job for `needs_review` (field exists on `MoyasarPayment`) |
| Expo 57 API drift | Rework | Read v57 docs first (per `AGENTS.md`); M0 checks |
| Single in-memory channel layer in production | Live updates fail across workers | Require `REDIS_URL` in prod checklist |
| Scope creep (loyalty, coupons) | Delay | Explicitly Phase 2/3 |

---

## 14. Open items for the owner

*(Settled in §4A: D1, D2, D4/D5, D6, D7, fee options, auto-accept, cancellation, hours, languages, accept
time-out, marketing. COD limits, radius, areas and fees are not open questions — each restaurant's owner sets
them in the admin panel.)*

Open after Milestone 0:

1. **Delivery fee VAT category** (§11, F1): standard, zero-rated or exempt? An accountant's decision; the
   system takes it as an admin setting and has no built-in value.
2. **Moyasar refunds:** does Moyasar charge for a refund, and how long does it take to reach the customer?
   (Not in the documentation I could read — ask Moyasar / check the account terms; it affects what the app tells
   the customer. See VERIFY V2.)
3. **Scheduler on the server** (§11, F7): confirm the production machine can run a command every minute
   (Task Scheduler/cron/systemd), as it already does for the ZATCA retry job.
4. **Marketing reading (§6.1):** "only verified numbers" is applied to app accounts; POS/QR customers keep the
   existing consent rules. Confirm, or say it must cover every customer.

### VERIFY — not confirmed from documentation (2026-12-16)

The code was not changed on a guess for any of these; each is flagged where it is used.

| # | What | Where it is used | How to settle it |
|---|---|---|---|
| V1 | The Moyasar form CDN addresses `https://cdn.moyasar.com/mpf/1.15.0/moyasar.js` and `.css` (the sample values in `eas.json`). Read from a search summary only; the docs page's own tags did not come through. | `restaurant-mobile/eas.json`, `src/config.ts`, `PaymentScreen.tsx` | Open Moyasar's "basic integration" page, copy the current `<link>`/`<script>` tags into the restaurant's build profile |
| V2 | Moyasar's **refund response body**, any **refund fee**, and **how long** a refund takes. The documented parts (method, path, secret key, no body = full refund, status becomes `refunded`) are used as written. | `orders/moyasar.refund_payment`, `delivery/orders.attempt_refund` (which re-reads the payment instead of trusting the response) | Moyasar support / account terms; one real test refund on a test payment |
| V3 | **3-D Secure return in a WebView on Android with inline HTML**: `onShouldStartLoadWithRequest` is documented as not called on the first load on Android, and nothing says how it behaves for `source={{ html }}`. | `PaymentScreen.tsx` | Test a test-card payment on a real Android phone; fallback: serve the payment page from the backend |
| V4 | Sentry React Native **`beforeSend`** (standard Sentry option, absent from the page I could read). | `restaurant-mobile/src/lib/sentry.ts` | Trigger a test error and inspect the event in Sentry for any personal data |
| V5 | The **exact WhatsApp authentication template** (language codes, button type) each restaurant's Meta account approves. The send format itself was verified. | `customers/otp.WhatsAppOtpSender`, `.env` `WHATSAPP_OTP_TEMPLATE_*` | After approval, send a real code to a test number |
| V6 | **Arabic permission text on iOS** (per-language `Info.plist` strings) and Expo 57's support for it; **Apple and Google store-policy wording** (account deletion, location disclosure, template apps). | `app.config.ts`, `docs/store-listing-checklist.md` | Re-read the current policies at submission; try a localized string in a TestFlight build |
| V7 | **The privacy policy** is a draft written from what the code does; PDPL specifics (retention period, cross-border wording, age) need a lawyer. | `docs/privacy-policy-draft.md` | Legal review per restaurant |
| V8 | The OpenStreetMap **tile policy** for the admin map (fine for one owner; heavy use needs a tile service). | `restaurant-admin/src/components/delivery/LocationMap.tsx` | Set `VITE_MAP_TILE_URL` to a service the restaurant has an account with |

---

## 15. Summary

Reuse what exists (branding API, menu API, distance maths, order/billing/Moyasar services, reviews, realtime),
add a clean `delivery` app and customer-account layer rather than bending the dine-in code, keep delivery
status separate from the kitchen order status, make the **server** the only authority on coverage, price and
payment, and ship in small verifiable milestones starting with a verification spike for tax and billing.
