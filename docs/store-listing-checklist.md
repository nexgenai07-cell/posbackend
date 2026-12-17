# Store listing checklist — one copy per restaurant

Each restaurant has **its own build** and publishes under **its own Apple Developer and Google Play accounts**
(docs/mobile-app-plan.md §4A, D1). Do this once per restaurant. Store policies change: re-read the current
App Store Review Guidelines and Google Play policy pages at submission time — items marked ⚠ are the ones most
likely to have changed or to be checked by a reviewer.

## 1. Accounts and identity (the restaurant owns these)
- [ ] Apple Developer Program account (organisation) — D-U-N-S number if required
- [ ] Google Play Console account (organisation) — identity verification complete
- [ ] EAS project created under the restaurant's Expo account; `EAS_PROJECT_ID` set in its profile
- [ ] Bundle ID (iOS) and package name (Android) chosen and **never changed later**; set in the profile
- [ ] APNs key and FCM credentials uploaded to Expo for push
- [ ] Moyasar **live** keys and webhook secret set on the backend (`.env`); webhook URL registered in Moyasar's dashboard (HTTPS)
- [ ] Google Maps keys (Android + iOS) created, **restricted** to this app's package / bundle id

## 2. Build profile (`eas.json` → copy of `example-restaurant`) — no `REPLACE` left
- [ ] `APP_NAME`, `APP_SLUG`, `APP_SCHEME`, `IOS_BUNDLE_ID`, `ANDROID_PACKAGE`, `EAS_PROJECT_ID`
- [ ] `EXPO_PUBLIC_API_BASE_URL` is **https** (a release build refuses anything else)
- [ ] `EXPO_PUBLIC_MOYASAR_FORM_JS` / `_CSS` / `_METHODS` (check the current URLs and version in Moyasar's docs)
- [ ] `GOOGLE_MAPS_ANDROID_KEY`, `GOOGLE_MAPS_IOS_KEY`; optional `NOTIFICATION_ICON` (96×96 all-white PNG)
- [ ] Optional: `EXPO_PUBLIC_SENTRY_DSN` (+ `SENTRY_ORG`, `SENTRY_PROJECT`, and `SENTRY_AUTH_TOKEN` as an EAS secret)
- [ ] Icon and splash for this restaurant (`APP_ICON`)

## 3. Permission purpose strings (what the user is told)
| Permission | Where it is set | Text (the restaurant name is filled in by the build) |
|---|---|---|
| Location, while in use (iOS `NSLocationWhenInUseUsageDescription`) | `app.config.ts` → expo-location plugin | "{name} uses your location to check that we can deliver to your address." |
| Notifications (iOS prompt / Android 13 runtime prompt) | asked in the app after the first order, never at launch | Apple shows its own prompt; the app explains the reason in Profile → Order notifications |
| Camera, microphone, contacts, photos | **not requested** | — (the old QR scanner and its camera permission were removed) |
- [ ] ⚠ Arabic versions of the location text for Arabic-language devices (per-locale Info.plist strings — check how Expo 57 supports them)
- [ ] Android: confirm only location and notifications appear in the merged manifest (`expo prebuild` / EAS build report)

## 4. Data disclosures (derive from docs/privacy-policy-draft.md)
- [ ] Privacy policy published at a **public URL** and linked in both stores and inside the app
- [ ] Apple "App Privacy": contact info (name, phone), location (precise, linked to user, used for app functionality), purchases/financial (payment reference only), identifiers (push token), diagnostics (crash data, no personal data)
- [ ] Google Play "Data safety": same list; data encrypted in transit; **users can request deletion** (in-app + web contact)
- [ ] ⚠ **Account deletion**: both stores require an in-app path (Profile → Delete my account ✔) and, for Google Play, a web link/contact for deletion requests — add it to the listing
- [ ] ⚠ Location: disclose that it is used only at delivery checkout, foreground only

## 5. Listing content (per language: Arabic + English)
- [ ] Name, subtitle/short description, full description, keywords, support URL, marketing URL
- [ ] Screenshots for every required device size; no placeholder content; show the restaurant's real menu
- [ ] Age rating questionnaire; category (Food & Drink); content rights
- [ ] ⚠ Apple 4.2 "minimum functionality" / template-app rule: each restaurant's app is its own build under its own account (not a generic multi-restaurant app) — confirm this is still acceptable at submission

## 6. Review notes for the store reviewers
- [ ] A test **backend** with delivery fully configured (Delivery Settings checklist empty), reachable over HTTPS, with real menu items
- [ ] Explain: no sign-up — the app asks name + phone at the first order; give a test phone number (and, if phone verification is on, how a reviewer receives the code)
- [ ] Explain location: needed only at delivery checkout; reviewers can use **Pickup** without it
- [ ] Explain payment: card payments through Moyasar (physical-goods exemption — food is delivered/collected, not digital content); provide a Moyasar **test** card for reviewers and say the build is in live mode if it is
- [ ] Explain that the app will show "closed" outside the restaurant's hours

## 7. Before submitting
- [ ] Backend `.env` throttle rates and `REDIS_URL` set; `delivery_tick` scheduled every minute; Task Scheduler heartbeat shows on Delivery Settings
- [ ] Owner's **Delivery Settings checklist is empty** and delivery/pickup are switched on
- [ ] A full order walked through on a real phone: browse → checkout → pay (online and cash) → accepted → kitchen → rider → delivered → review → reply
- [ ] Cancel before accept (refund appears), reject (refund), accept time-out (cancel + refund) — each on a test payment
- [ ] Push received on iOS and Android; tapping it opens the order
- [ ] Arabic (RTL) and English screens checked; small phone and large phone
- [ ] TestFlight (iOS) / internal testing track (Android) with at least the owner and one staff member
- [ ] Staged rollout (small percentage first); `/security-review` of the branch done; load test run on staging (loadtest/)
