# Next steps — aap ko ab kya karna hai

Likha: 2026-12-16. Ye file **aap ke karne wale kaam** ki list hai: migration, testing, aur jo abhi baqi hai.
Poori technical detail `docs/mobile-app-plan.md` ke §11 aur §14 mein hai; ye file usi ko ek order mein, checkbox ke saath rakhti hai.

**Ek baat pehle:** maine ab tak koi `migrate`, `test`, `npm run build` ya EAS build nahi chalaya. Code likha gaya hai, type-check hua hai
(`compileall`, `manage.py check`, dono `tsc`), lekin kisi asli database ya phone par nahi chala. Is liye pehli run mein chhote errors aana
**normal** hai. Har step ke neeche likha hai ke fail ho to mujhe kya bhejna hai.

---

## Part 1 — Tayyari (migration se pehle)

### 1.1 Backup (zaruri)
- [ ] PostgreSQL/Neon: `pg_dump "<DATABASE_URL>" -Fc -f backup-2026-12-16.dump` (ya Neon mein branch/snapshot banayein)
- [ ] SQLite: `db.sqlite3` ki copy
- [ ] **Pehli baar database ki copy par chalayein**, asli par nahi. Do migrations paise aur customers ki tables ke unique rules badalti hain:
  `Bill` (ab sirf table wale bills par rule) aur `Customer` (ab sirf un rows par jin ka app account nahi).

### 1.2 Backend packages
```
cd restaurant-backend
venv\Scripts\python.exe -m pip install -r requirements.txt
```
- [ ] Expected: bina error ke khatam. Naya package sirf `sentry-sdk>=2.70.0` hai.
- Note: aap ke venv mein `reportlab`, `arabic-reshaper`, `python-bidi` pehle nahi the; maine install kar diye hain. Dusri machine par yehi command chalani hogi.

### 1.3 `.env` (backend) — jo bharna hai
Khali chhodne ka matlab: wo endpoint **jaan-boojh kar band** rehta hai (503). Ye bug nahi, rule hai.

| Setting | Kis ke liye | Misal |
|---|---|---|
| `APP_THROTTLE_REGISTER`, `APP_THROTTLE_REFRESH`, `APP_THROTTLE_OTP_REQUEST`, `APP_THROTTLE_OTP_VERIFY`, `APP_THROTTLE_DELIVERY_CHECK`, `APP_THROTTLE_ORDER`, `APP_THROTTLE_ORDER_PAY` | app ke saare endpoints (**7 ki 7 bharni hain**) | `30/hour` |
| `MOYASAR_SECRET_KEY`, `MOYASAR_PUBLISHABLE_KEY`, `MOYASAR_WEBHOOK_SECRET` | online payment aur refund | Moyasar dashboard se |
| `REDIS_URL` | live updates (production mein **zaruri**) | `redis://...` |
| `OTP_CODE_TTL_SECONDS`, `OTP_MAX_VERIFY_ATTEMPTS`, `OTP_MAX_SENDS`, `OTP_SEND_WINDOW_SECONDS`, `WHATSAPP_OTP_TEMPLATE_NAME`, `WHATSAPP_OTP_TEMPLATE_LANGUAGE` | **sirf agar** koi restaurant phone verification on kare | — |
| `SENTRY_DSN`, `SENTRY_ENVIRONMENT`, `SENTRY_TRACES_SAMPLE_RATE` | error reporting (optional) | khali = off |
| `EXPO_ACCESS_TOKEN` | sirf agar Expo project mein push security on hai | — |

- [ ] Kam se kam 7 throttle rates + (online payment chahiye to) Moyasar keys bhar dein.

---

## Part 2 — Migration

```
cd restaurant-backend
venv\Scripts\python.exe manage.py makemigrations --check --dry-run
venv\Scripts\python.exe manage.py migrate
```
- [ ] Pehli command ka expected: `No changes detected`.
- [ ] `migrate` ka expected — ye 8 migrations `OK` hon:
  `accounts.0011` · `branches.0008` · `orders.0019` · `delivery.0001` · `customers.0003` · `customers.0004` · `notifications.0001` · `reviews.0002`
- [ ] Phir check: `venv\Scripts\python.exe manage.py check` → `System check identified no issues` (SQLite par ek `W047` warning aa sakti hai; PostgreSQL par nahi aati).

**Agar migrate fail ho:** poora error mujhe bhej dein. Database copy par tha to kuch nahi bigda; backup se wapas ja sakte hain.
Phir se shuru karna ho: copy delete karke backup se dobara banayein.

**Kya badla (taake pata ho):** rider role · branch ki branding fields · app order ka source `app` · `Bill` ka unique rule · `MoyasarRefund` ·
poori `delivery` app · customer accounts/addresses/OTP/merge-log · `Customer.account` aur uske naye unique rules · push device tokens · reviews ke naye fields.

---

## Part 3 — Testing

### 3.1 Automatic tests (backend)
```
venv\Scripts\python.exe manage.py test delivery customers common.test_sentry
venv\Scripts\python.exe manage.py test
```
- [ ] Dono `OK` hon. **Doosri command sab se zaruri hai**: ye purane dine-in / POS / QR / billing / ZATCA / reports / marketing ke saare tests
  naye code par dobara chalati hai. Agar koi purana test fail ho to wo **regression** hai (mere code ne kuch tora) — fauran mujhe bhejein.
- Pehli command ke naye tests: delivery settings, fee modes, hours, order ka poora flow, refund, timeouts, riders, reviews, push,
  app customers, merge, Sentry scrubber.

**Fail ho to mujhe bhejein:** command, aur `FAIL:` / `ERROR:` wale hisse ka poora traceback. Ek saath sab bhej dein, main ek baar mein theek kar dunga.

### 3.2 Admin
```
cd restaurant-admin
npm install
npx tsc --noEmit -p tsconfig.app.json
npm run build
```
- [ ] `tsc` mein **sirf 2 errors** hon: `OrdersPage.tsx(161)` aur `OrderDetailsPage.tsx(70)` — `Property 'staff' does not exist on type 'LoginChoices'`.
  Ye mere nahi hain: aap ke abhi commit na hue login rework (`src/lib/api/auth.ts`) ne `LoginChoices.staff` hata diya, aur ye do pages ab bhi use karte hain.
  **Inhein pehle theek karein**, warna `npm run build` (jo `tsc -b` chalata hai) ruk jayega. Chahein to mujhe kahein, main kar dun.
- [ ] Doosre koi error aayein to bhejein.

### 3.3 Mobile
```
cd restaurant-mobile
npx expo install react-native-maps @sentry/react-native expo-secure-store expo-notifications expo-constants react-native-webview
npx tsc --noEmit
npx expo-doctor
```
- [ ] `tsc` exit 0 (mere paas ye saaf tha).
- [ ] `expo-doctor` shayad `expo-camera` / `expo-audio` ko "unused" kahe → `npm uninstall expo-camera expo-audio`.
- [ ] `.env.example` ko `.env` banayein, `EXPO_PUBLIC_API_BASE_URL` mein apne computer ka **LAN IP** likhein (`localhost` nahi), phir `npx expo start`.

### 3.4 Scheduler (timeouts ke liye zaruri)
`delivery_tick` har minute chalna chahiye, warna na accept-timeout cancel hoga, na manager ko alert jayega, na refund retry hoga.
```
schtasks /Create /SC MINUTE /MO 1 /TN "restaurant-delivery-tick" /TR "C:\Users\momina\Documents\GitHub\Nexgen-projects\restaurant-backend\delivery\delivery_tick.bat" /RU SYSTEM
```
- [ ] 2-3 minute baad `delivery_tick.log` (manage.py ke saath) mein har minute ek line aaye:
  `alerted=0 timed_out=0 payment_expired=0 late_payment_refunds=0 refund_retries=0 review_requests=0`
- [ ] Admin → Delivery settings ke upar "Timers last ran …" dikhe.
- Linux par: `* * * * * cd /path/to/restaurant-backend && venv/bin/python manage.py delivery_tick >> delivery_tick.log 2>&1`

### 3.5 Haath se poora flow (staging par, asli customers se pehle)
Ye order sab se zaruri hai. Har step ke saath likha hai kya dikhna chahiye.

**A. Setup (admin)**
1. [ ] Rider role ka staff banayein (Staff → naya → Delivery rider).
2. [ ] Delivery settings kholein. Upar ki **checklist** dekhein: jo bhi "baqi hai" likha ho, wo bharein (coverage, fee type, minimum order, COD/online, cashier timeout, hours, verification, branch location map par).
3. [ ] Checklist khali hone par hi "Accept delivery orders" on ho sakta hai. Ho gaya to: map par circle radius dikhaye.
4. [ ] Delivery hours aur (pickup ke liye) restaurant hours daalein.
5. [ ] Settings → App branding: colour, banner, support phone, closed message.

**B. Cash order**
6. [ ] App kholein → menu bina login ke dikhe → item add → cart → Checkout.
7. [ ] Delivery chunein → "Use my location" → permission mange → map par pin aaye → pin ko khinch kar sahi jagah par rakhein.
8. [ ] Server ka jawab dikhe: fee, km, ETA. **Radius ke bahar** ka address: "outside delivery range", order ka button band.
9. [ ] Naam + phone (pehli baar) → Place order. Order screen par "Waiting for the restaurant" aur deadline dikhe.
10. [ ] Admin Delivery board par order aaye (cashier ko bhi) → **Accept** → kitchen screen par aaye (waiter ke baghair).
11. [ ] Kitchen mein tayyar karein → app mein status khud badle (Preparing → Ready).
12. [ ] Rider se: Assign rider → "Out for delivery" → "Delivered" (cash daalein) → app mein "Delivered", order PAID.

**C. Cancel / reject / timeout**
13. [ ] Naya order → accept se **pehle** customer "Cancel" kare → cancel ho jaye.
14. [ ] Accept ke **baad** cancel ka button na dikhe, "Contact the restaurant" dikhe.
15. [ ] Naya order → cashier **Reject** (wajah ke saath) → cancel.
16. [ ] Naya order, kisi ko accept na karein → **aadhe waqt par** manager ko alert, **poore waqt par** order cancel (scheduler chal raha ho).

**D. Online payment**
17. [ ] Online order → "Awaiting payment" dikhe; **cashier ko abhi nazar na aaye**.
18. [ ] Moyasar **test card** se pay karein → order cashier queue mein aa jaye (payment confirm hone ke baad hi).
19. [ ] Accept se pehle cancel / ya cashier reject → **refund automatic**; app mein "refund pending" phir "refunded".
20. [ ] Payment adhoori chhor dein → window khatam hone par order khud cancel.

**E. Baqi**
21. [ ] Delivery ke baad review do → admin Reviews mein "pending" → approve → reply likhein → app mein reply dikhe.
22. [ ] Push aaye (iOS aur Android dono) aur tap par wahi order khule.
23. [ ] Arabic (RTL) aur English dono dekhein.
24. [ ] Pickup order (restaurant hours ke andar) → "Collected" → cash.
25. [ ] Admin → App customers: list, block (blocked customer order na kar paye), duplicates, merge.
26. [ ] Delivery report aur dashboard ke KPI cards dikhen.
27. [ ] **Purana kaam ek baar zaroor:** dine-in table order, POS payment, QR order, kitchen — sab pehle jaise chalein, aur unke totals/invoices mein koi farq na ho.

---

## Part 4 — Production se pehle

- [ ] Har restaurant ke liye `eas.json` ka `example-restaurant` profile copy karein, **har `REPLACE` bharein** (https URL, bundle IDs, EAS project id, Moyasar URLs, Maps keys).
- [ ] Har restaurant ka apna Apple Developer + Google Play account (`docs/store-listing-checklist.md` ke mutabiq).
- [ ] Privacy policy (`docs/privacy-policy-draft.md`) wakeel se dekhwayein, **[RESTAURANT: …]** wali jagah bharein, public URL par lagayein.
- [ ] Moyasar mein webhook URL (HTTPS) register karein.
- [ ] Load test staging par chalayein (`loadtest/README.md`): `pip install locust` phir `LOAD_LAT=… LOAD_LNG=… locust -f loadtest/locustfile.py --host https://staging…` (**production par nahi**).
- [ ] `/security-review` chalayein.
- [ ] TestFlight / internal testing track → phir staged rollout.

---

## Part 5 — Jo abhi baqi hai

### 5.1 VERIFY (docs se confirm nahi hua — asli test se hi pata chalega)
Poori table `docs/mobile-app-plan.md` §14 mein hai (V1–V8). Sab se zaruri:

| # | Kya | Kaise settle karein |
|---|---|---|
| V1 | Moyasar form ke CDN URLs (`cdn.moyasar.com/mpf/1.15.0/moyasar.js` / `.css`) — search summary se liye, page ke apne tags nahi aaye | Moyasar ke "basic integration" page se current tags copy karke profile mein daalein |
| V2 | Refund ka response body, refund ki fees, aur kitni der mein customer tak pahunchta hai | Moyasar support se poochein + ek test refund |
| V3 | **Android WebView mein 3-D Secure ki wapsi** — docs kehte hain Android par pehle load par callback nahi chalta, aur inline HTML ke baare mein kuch nahi likha | Asli Android phone par test card se pay karke dekhein. Fail ho to payment page backend se serve karni hogi (mujhe batayein) |
| V4 | Sentry mobile ka `beforeSend` | Ek test error bhejein aur Sentry mein dekhein ke koi personal data nahi |
| V5 | WhatsApp authentication template ki exact shape (har restaurant ka apna Meta account) | Template approve hone ke baad ek asli code bhej kar |
| V6 | iOS par Arabic permission text, store policies ke alfaaz | Submission ke waqt current policies dobara padhein |
| V7 | Privacy policy ke legal alfaaz (retention, cross-border, umar) | Wakeel |
| V8 | Admin map ke OpenStreetMap tiles (ek owner ke liye theek, zyada istemal par nahi) | `VITE_MAP_TILE_URL` mein apni tile service |

### 5.2 Kaam jo adhoora hai
- Admin ke 2 `tsc` errors (aap ka login rework) — upar 3.2.
- "Repeat customers" report ka spend abhi sirf items ginta hai (delivery fee shamil nahi).
- App customers ki list sirf naye 200 dikhati hai (paging nahi); admin Orders list mein "app" ka filter hai, delivery ki alag detail nahi.
- Kisi ne EAS build nahi banayi aur phone par app nahi kholi — pehla asli build bhi ek test hai.
- Load test aur privacy policy: script/draft maujood, **chalaye/dekhe nahi gaye**.

### 5.3 Jo plan mein jaan-boojh kar baad ke liye hai
Rider ka live map, Apple Pay, scheduled orders (baad mein order), SMS (koi provider nahi juda), alag rider app, coupons/loyalty.

---

## Agar kuch toote — mujhe kya bhejna hai
1. **Kaun si command** chalayi (poori line).
2. **Poora error** (traceback, sirf aakhri line nahi).
3. Agar app/phone mein masla ho: kaun sa screen, kya dabaya, kya hona chahiye tha, kya hua, aur (ho sake to) screenshot.
4. Test fail hua to test ka naam (`FAIL: test_...`).

Ek saath poora output bhej dein; main sab theek karke batata hoon kya badla.
