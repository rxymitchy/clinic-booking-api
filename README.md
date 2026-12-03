# Clinic Booking API

A REST API for a small clinic (5 doctors, 30-minute slots) where patients can see free
slots, book, cancel and reschedule appointments, built with **Django REST Framework +
PostgreSQL**, tested with **pytest**, and shipped by **GitHub Actions → Render**.

| | |
|---|---|
| **Live API** | `https://<your-service>.onrender.com` ← _fill in after first deploy_ |
| **Interactive docs (Swagger)** | `<live-url>/docs` |
| **Health check** | `<live-url>/health` |
| **Deploy branch** | `main` (merge a PR into `main` → tests → deploy) |
| **AI reflection (Section 4)** | [AI_REFLECTION.md](AI_REFLECTION.md) |

> The free Render instance sleeps when idle; the first request after a pause can take
> ~30-50 s while it wakes up.

---

## Contents
1. [Quick API tour](#1-quick-api-tour)
2. [System design (Section 1)](#2-system-design-section-1)
3. [Implementation notes (Section 2)](#3-implementation-notes-section-2)
4. [Assumptions & ambiguous requirements](#4-assumptions--ambiguous-requirements)
5. [Running locally](#5-running-locally)
6. [Tests](#6-tests)
7. [Deployment & CI/CD (Section 3)](#7-deployment--cicd-section-3)
8. [What I would do next](#8-what-i-would-do-next)

---

## 1. Quick API tour

| Method & path | Purpose | Success | Typical errors |
|---|---|---|---|
| `GET /doctors/{id}/availability?date=YYYY-MM-DD` | Free 30-min slots for a doctor on a day | 200 | 400 bad/missing date, 404 doctor |
| `POST /appointments` | Book a slot | 201 | 400 invalid slot, 404 doctor/patient, 409 slot taken |
| `PATCH /appointments/{id}/cancel` | Cancel with a reason; slot becomes bookable | 200 | 400 no reason, 404, 409 already cancelled |
| `PATCH /appointments/{id}/reschedule` | Move to a new slot (validated like a new booking) | 200 | 400 invalid slot, 404, 409 cancelled / slot taken |
| `GET /patients/{id}/appointments` | **Bonus:** upcoming appointments, soonest first | 200 | 404 patient |
| `GET /doctors`, `GET/POST /patients`, `GET /appointments/{id}` | Supporting endpoints so the API can be explored end-to-end | 200/201 | |
| `GET /health` | Liveness + DB check + deployed commit SHA | 200 | |

**Bonus rule implemented:** bookings (and reschedules) within **1 hour of now** are rejected,
and such slots are hidden from availability.

```bash
BASE=http://localhost:8000          # or the live URL

curl "$BASE/doctors"                                     # seeded: 5 doctors, ids 1-5
curl "$BASE/doctors/1/availability?date=2030-01-08"

curl -X POST "$BASE/appointments" -H 'Content-Type: application/json' \
  -d '{"doctor_id": 1, "patient_id": 1, "start_at": "2030-01-08T09:00:00+03:00", "reason": "Check-up"}'

curl -X PATCH "$BASE/appointments/1/reschedule" -H 'Content-Type: application/json' \
  -d '{"start_at": "2030-01-08T14:30:00+03:00"}'

curl -X PATCH "$BASE/appointments/1/cancel" -H 'Content-Type: application/json' \
  -d '{"reason": "Feeling better"}'

curl "$BASE/patients/1/appointments"
```
_(Use a date within the next 90 days that falls on a working day; `/docs` lets you try everything in the browser.)_

Every error has the same shape, with a **stable machine-readable code** clients can branch on:

```json
{
  "error": {
    "code": "SLOT_TAKEN",
    "message": "This slot has already been booked.",
    "details": {"doctor_id": 1, "start_at": "2030-01-08T09:00:00+03:00"}
  }
}
```

---

## 2. System design (Section 1)

### 2.1 Requirements distilled
- **Functional:** list free slots per doctor/day; book; cancel (with reason); reschedule; a
  patient's upcoming appointments.
- **The invariant that matters most:** _a slot, once booked, must not be available to anyone
  else_, including when two patients click "book" at the same instant.
- **Non-functional:** correct across time zones, clear errors, auditable (this is health
  data), cheap to run now and straightforward to grow ("starting small but want to grow").

### 2.2 Domain model

```mermaid
erDiagram
    DOCTOR ||--o{ WORKING_HOURS : "works"
    DOCTOR ||--o{ APPOINTMENT : "sees"
    PATIENT ||--o{ APPOINTMENT : "books"
    APPOINTMENT ||--o{ APPOINTMENT_EVENT : "audit trail"

    DOCTOR { bigint id  string first_name  string last_name  string specialty  bool is_active }
    WORKING_HOURS { bigint id  fk doctor_id  int weekday  time start_time  time end_time }
    PATIENT { bigint id  string first_name  string last_name  string email UK  string phone_number }
    APPOINTMENT { bigint id  fk doctor_id  fk patient_id  timestamptz start_at  timestamptz end_at  enum status  string reason  string cancellation_reason  timestamptz cancelled_at }
    APPOINTMENT_EVENT { bigint id  fk appointment_id  enum event_type  timestamptz previous_start_at  timestamptz new_start_at  string note  timestamptz created_at }
```

| Model | Why it exists |
|---|---|
| **Doctor** | The bookable resource. `is_active` lets the clinic stop bookings without deleting history. |
| **WorkingHours** | A weekly recurring block in clinic-local time. Several blocks per day are allowed, so lunch breaks/split shifts are modelled naturally (e.g. 09:00-13:00 + 14:00-17:00). Validated to sit on 30-min boundaries and not overlap. |
| **Patient** | Who books. Unique email. |
| **Appointment** | A patient holding one slot with one doctor. `status` is `booked` or `cancelled`; cancelled rows are kept, not deleted. |
| **AppointmentEvent** | Append-only audit log (booked / rescheduled / cancelled, with old & new time and reason). In healthcare "who moved this and why?" must be answerable later. |

### 2.3 Key design decisions

**1. Slots are computed, not stored.**
There is no `Slot` table. Availability = expand the doctor's `WorkingHours` for that weekday into
30-minute slots, minus slots held by a `booked` appointment, minus slots less than 1 hour away.

- ✅ No nightly job to pre-generate slots, no millions of empty rows, and changing a doctor's
  hours takes effect immediately.
- ⚖️ Trade-off: availability costs one small query per request instead of a lookup. For 5
  doctors (even 500) with ~16 slots/day that is negligible; a cache can be added later (§8).

**2. Double booking is prevented by the database, not just by application code.**
`Appointment` has a **partial unique index**:

```sql
UNIQUE (doctor_id, start_at) WHERE status = 'booked'
```

A "check then insert" in Python alone has a race window: two requests can both see the slot as
free and both insert. With the partial index, PostgreSQL guarantees only one succeeds; the loser's
`IntegrityError` is translated into the same clean `409 SLOT_TAKEN`. Because the index only covers
`booked` rows, **cancelling just flips the status and the slot is immediately bookable again**,
while the cancelled row stays for history. A second partial index on `(patient_id, start_at)`
stops a patient being booked with two doctors at the same time.

- ⚖️ Alternatives considered: `SELECT … FOR UPDATE` on a slot row (needs a slot table, see #1);
  `SERIALIZABLE` isolation (works, but retries complicate every write); a distributed lock /
  Redis (extra infrastructure, still needs the DB as the source of truth). The constraint is the
  simplest thing that is _provably_ correct. It is exercised by a real 8-thread race test on
  PostgreSQL in CI (`tests/test_concurrency.py`).

**3. Cancel and reschedule lock the appointment row** (`SELECT … FOR UPDATE`), so a cancel and a
reschedule of the same appointment cannot interleave.

**4. Reschedule updates the existing appointment in place** (same `id`, new `start_at`) inside one
transaction. The old slot is freed and the new slot claimed atomically, and the patient keeps the same
reference. The move is recorded in `AppointmentEvent`. It reuses exactly the same
`validate_slot()` as booking, as the brief requires.

**5. Time zones.** Everything is stored as UTC `timestamptz`. The clinic's wall clock is
`Africa/Nairobi` (configurable): working hours are defined in it, availability is returned in it
(with `+03:00` offset), and a naive `start_at` from a client is interpreted in it. A test pins
"09:00 Nairobi == 06:00 UTC" so this can't silently regress.

**6. Layered code, with business rules independent of the web framework.**

```
HTTP request
   │
   ▼
clinic/api/        serializers (input shape only) · views (thin) · exception handler (one error format)
   │
   ▼
clinic/services/   availability.py (slot maths)  ·  booking.py (book / cancel / reschedule rules,
   │               transactions, locking)
   ▼
clinic/models.py   tables + DB constraints (the last line of defence)
clinic/errors.py   domain errors: stable code + message + HTTP status
```

Views never contain business rules; services never import DRF. That makes the rules easy to test
directly, reusable from other entry points (admin, a queue consumer, a future USSD/SMS channel),
and **straightforward to port to a Go service**: the service functions map one-to-one onto Go
use-case functions, and `errors.py` mirrors the stable-error-code approach.

**7. HTTP status policy.**
`400` = the request is invalid on its own (malformed, outside working hours, past, < 1 h away,
not on a :00/:30 boundary) · `404` = referenced doctor/patient/appointment doesn't exist ·
`409` = valid request that conflicts with current state (slot taken, already cancelled,
rescheduling a cancelled appointment).

### 2.4 Growing beyond one small clinic

| When… | Then… |
|---|---|
| More doctors / traffic | App is stateless → scale horizontally behind the load balancer; add a short-TTL cache on availability, invalidated on book/cancel/reschedule. |
| Multiple branches | Add `Clinic/Location` with its own timezone; `Doctor` belongs to a location (the TZ is already a setting, not hard-coded). |
| Variable slot lengths / services | Move slot length from settings onto `Doctor` or an `AppointmentType`, and switch the uniqueness rule to a PostgreSQL exclusion constraint on `tstzrange(start_at, end_at)` so overlapping ranges are rejected. |
| Leave, holidays, ad-hoc closures | Add `ScheduleException(doctor, start, end)` and subtract it in `working_slots()`: one place to change. |
| Notifications (SMS/email reminders) | Publish domain events (we already write `AppointmentEvent`) to a queue; a worker sends messages. Keeps the booking request fast. |
| Real users | Auth (JWT/OAuth2) with patients only able to see and modify their own appointments, and staff roles for admin. |

---

## 3. Implementation notes (Section 2)

```
config/                  Django project (settings via environment variables, urls, wsgi)
clinic/
  models.py              Doctor, WorkingHours, Patient, Appointment, AppointmentEvent (+ constraints)
  errors.py              Domain errors with stable codes and HTTP status
  services/
    availability.py      Slot generation and availability
    booking.py           Book / cancel / reschedule / patient upcoming, transactions and locking
  api/
    serializers.py       Input/output shapes
    views.py             Thin HTTP handlers
    urls.py              Routes (no trailing slash, matching the spec)
    exceptions.py        Single error envelope for domain + DRF errors
  management/commands/seed_clinic.py   Idempotent demo data (5 doctors, 3 patients)
tests/                   pytest suite (see §6)
bin/start.sh             Container entrypoint: migrate → seed → gunicorn
.github/workflows/ci-cd.yml   CI/CD pipeline
```

Seeded doctors (Africa/Nairobi time), chosen to exercise different shapes of schedule:

| id | Doctor | Hours |
|---|---|---|
| 1 | Dr. Amina Otieno, GP | Mon-Fri 09:00-13:00 and 14:00-17:00 (lunch break) |
| 2 | Dr. Brian Kamau, Paediatrics | Mon-Fri 08:00-12:00, Sat 09:00-12:00 |
| 3 | Dr. Cynthia Wanjiru, OB/GYN | Mon, Wed, Fri 10:00-16:00 |
| 4 | Dr. David Mwangi, Internal Medicine | Mon-Fri 13:00-19:00 |
| 5 | Dr. Esther Njeri, Dermatology | Tue, Thu 09:00-15:30 |

Patients 1-3 are seeded; create more with `POST /patients`.

---

## 4. Assumptions & ambiguous requirements

The brief says to make a decision and record it. These are mine:

| Question | Decision | Reasoning |
|---|---|---|
| Authentication? | **Out of scope.** `patient_id` is passed in the body. | Not asked for; would be the first production addition (§8). Kept settings ready (DRF auth classes). |
| What timezone are working hours in? | Clinic local time, `Africa/Nairobi`; storage in UTC. | Doctors think in local wall-clock time; UTC storage avoids ambiguity. |
| Can a slot straddle the end of a block (16:45 when hours end 17:00)? | No. Only whole 30-min slots that fit are offered and bookable. | "Works in 30-minute slots." |
| Slot alignment | Slots start at :00/:30 from the block start; `09:15` → `400 SLOT_NOT_ALIGNED`. | Keeps the grid predictable for patients and the uniqueness check exact. |
| "Not in the past" vs "within 1 hour" | Both enforced with distinct codes: `SLOT_IN_PAST` and `SLOT_TOO_SOON`. Lead time is configurable (`CLINIC_MIN_BOOKING_LEAD_MINUTES`). | Different user messages; the clinic may want 2 h or 0 later. |
| How far ahead can you book? | 90 days (`CLINIC_BOOKING_HORIZON_DAYS`). | Prevents bookings against schedules that will certainly change, and bounds data. |
| Availability for a past date / day off / inactive doctor | `200` with an empty `slots` list. | "No free slots" is a valid answer, not an error. Unknown doctor is still `404`. |
| Cancel/reschedule an appointment that has already started | `409 APPOINTMENT_ALREADY_STARTED`. | Changing history isn't a cancellation; that's a "no-show/completed" status (future work). |
| Is a cancellation reason required? | Yes, non-blank. | The brief says "cancel … with a reason"; useful clinically. |
| Reschedule to another doctor? | No, same doctor; to change doctor, cancel and book. | Changing doctor is a different clinical decision; keeps the endpoint's meaning narrow. |
| Reschedule to the same time | `400 SAME_SLOT`. | Almost certainly a client bug; better surfaced than silently "succeeding". |
| Same patient, two doctors, same time | Blocked: `409 PATIENT_DOUBLE_BOOKED`. | A patient can't be in two rooms. |
| Can a cancelled appointment be "un-cancelled"? | No. Book again. | Keeps state transitions one-way and simple: `booked → cancelled`. |
| `/patients/{id}/appointments` content | Only `booked` and not-yet-started, sorted by `start_at`. | "Upcoming" per the bonus spec. |

---

## 5. Running locally

**Option A: Docker (closest to production, uses PostgreSQL)**
```bash
docker compose up --build
# → http://localhost:8000/docs   (migrations + seed data run automatically)
```

**Option B: plain Python (SQLite, zero setup)**
```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
export DJANGO_DEBUG=true             # Windows PowerShell: $env:DJANGO_DEBUG="true"
python manage.py migrate
python manage.py seed_clinic
python manage.py runserver
```

To use Postgres without Docker for the app: `export DATABASE_URL=postgres://user:pass@localhost:5432/clinic`.
All configuration is via environment variables; see [.env.example](.env.example).

---

## 6. Tests

```bash
pytest --cov                       # SQLite by default
DATABASE_URL=postgres://... pytest # also runs the real concurrency test
pre-commit install                 # optional: ruff + black on every commit
```

**60+ tests, ~98% coverage of the `clinic` package.** Time is frozen with `freezegun` so
"past" and "within 1 hour" rules are deterministic. What's covered:

- **Availability:** correct slot grid around a lunch break, booked slots hidden, slots < 1 h
  hidden, non-working days, past dates, partial blocks, invalid/missing `date`, unknown doctor,
  UTC ↔ Nairobi correctness.
- **Booking:** happy path, UTC and naive inputs, slot taken (409), patient double-booked (409),
  before hours / lunch / after hours / weekend / misaligned / past / < 1 h / > 90 days (400),
  exact 1-hour boundary, inactive doctor, unknown ids (404), field-level validation errors.
- **Race safety:** the DB constraint rejects a duplicate even when app checks are bypassed;
  a cancelled slot can be rebooked; a lost race surfaces as `SLOT_TAKEN`, not a 500; and on
  PostgreSQL, **8 threads booking the same slot simultaneously → exactly 1 wins**.
- **Cancel:** frees the slot (and someone else can book it), double cancel (409), reason
  required, already started, unknown id.
- **Reschedule:** old slot freed and new slot taken, audit event written, cross-day move,
  cancelled (409), target taken (409, original unchanged), every fresh-booking rule re-applied.
- **Bonus:** upcoming list sorted, excludes cancelled and past.

---

## 7. Deployment & CI/CD (Section 3)

**Hosting:** [Render](https://render.com): one Docker web service + one managed PostgreSQL,
declared in [render.yaml](render.yaml) (infrastructure as code). Render was chosen for a free tier
with managed Postgres and zero ops; the same Docker image runs unchanged on Google Cloud Run, AWS
ECS or Fly.io.

**Pipeline:** [.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)

```
 Pull request → main/develop            Merge (push) to main
 ───────────────────────────            ────────────────────
 ┌──────────────────────────┐           ┌──────────────────────────┐
 │ test job                 │           │ test job (same as left)  │
 │ • ruff + black --check   │           └────────────┬─────────────┘
 │ • migrations in sync     │                        │ only if green
 │ • pytest on PostgreSQL 16│           ┌────────────▼─────────────┐
 │   (incl. race test),     │           │ deploy job               │
 │   coverage ≥ 85 %        │           │ • POST Render deploy hook│
 │ • docker build           │           │ • poll /health until it  │
 └──────────────────────────┘           │   reports THIS commit SHA│
   PR is blocked if red                 │ • smoke-test /doctors    │
                                        └──────────────────────────┘
```

- **Which branch deploys:** `main`. Work happens on feature branches → PR → tests must pass →
  merge to `main` → automatic deploy. (`develop` is also tested on PRs, for a GitFlow-style
  integration branch.)
- **Why trigger via a deploy hook instead of Render auto-deploy:** Render's auto-deploy is
  turned off (`autoDeploy: false`) so **nothing reaches production unless the test job passed
  for that exact commit**. The deploy job then confirms the new commit is actually serving traffic
  (the `/health` endpoint returns `RENDER_GIT_COMMIT`), so a failed rollout fails the pipeline
  instead of passing silently.
- On start, the container runs `migrate` (additive migrations only) and the idempotent seed, then
  Gunicorn.

**One-time setup** (reproducible from scratch):
1. Push this repo to GitHub. In Render: **New → Blueprint** → select the repo (creates the web
   service and database from `render.yaml`).
2. Render service → Settings → **Deploy Hook**: copy the URL.
3. GitHub repo → Settings → Secrets and variables → Actions:
   - secret `RENDER_DEPLOY_HOOK_URL` = the deploy hook URL
   - variable `PRODUCTION_URL` = `https://<your-service>.onrender.com`
4. GitHub → Settings → Branches: protect `main` (require PR + the **Lint & test** check).

---

## 8. What I would do next

- **Auth & authorization:** patients act only on their own appointments; staff/admin roles.
- **Notifications:** SMS/email confirmation and reminders via a queue worker, driven by `AppointmentEvent`.
- **Schedule exceptions:** leave, public holidays, ad-hoc closures.
- **Appointment lifecycle:** `completed` / `no_show` statuses.
- **Idempotency keys** on `POST /appointments` so a client retry after a timeout can't create confusion.
- **Observability:** structured JSON logs with request IDs, error tracking (e.g. Sentry), metrics on booking conflicts.
- **Rate limiting** on booking endpoints to stop slot-hoarding bots.
- **Availability caching** once traffic justifies it.
