# Clinic Booking API

REST API for a clinic with 5 doctors: patients see free slots, hold a time while they
register, book, cancel and reschedule. Built with **Django REST Framework + PostgreSQL**,
tested with **pytest**, deployed to **Render** by **GitHub Actions**.

| | |
|---|---|
| **Live API** | https://clinic-booking-api-czmw.onrender.com |
| **Interactive docs** | https://clinic-booking-api-czmw.onrender.com/docs |
| **Deploy branch** | `main` |

> Hosted on Render's free plan: after a period with no traffic the service sleeps, and
> the first request can take up to a minute while it wakes up.

---

## 1. System design

### Components

```mermaid
flowchart TD
    A["Patient app / website"] -->|HTTP JSON| B["API layer · clinic/api<br/>checks input format, one error format"]
    B --> C["Service layer · clinic/services<br/>booking rules, holds, transactions"]
    C --> D[("PostgreSQL<br/>final guard: one active claim per doctor per slot")]
```

- **API layer:** serializers check the shape of the request; views are thin; one exception
  handler returns every error as `{"error": {"code", "message", "details"}}`.
- **Service layer:** all business rules. It does not depend on Django REST Framework, so
  each function (`hold_slot`, `book_appointment`, `cancel_appointment`, ...) maps one-to-one
  onto a Go use case, which makes moving this service to Go straightforward.
- **Database:** constraints make double booking impossible even if two requests arrive at
  the same instant.

### Data model

```mermaid
erDiagram
    DOCTOR ||--o{ WORKING_HOURS : has
    DOCTOR ||--o{ APPOINTMENT : sees
    PATIENT o|--o{ APPOINTMENT : books
    APPOINTMENT ||--|{ SLOT_CLAIM : "occupies (one per 30 min)"
    APPOINTMENT ||--o{ APPOINTMENT_EVENT : "audit log"

    DOCTOR { bigint id  string name  string specialty  bool is_active }
    WORKING_HOURS { int weekday  time start_time  time end_time }
    PATIENT { bigint id  string name  string email  string phone }
    APPOINTMENT { bigint id  timestamptz start_at  timestamptz end_at  enum status  uuid hold_token  timestamptz hold_expires_at }
    SLOT_CLAIM { timestamptz start_at  bool is_active }
    APPOINTMENT_EVENT { enum event_type  timestamptz previous_start_at  timestamptz new_start_at  string note }
```

| Model | Purpose |
|---|---|
| `Doctor` | The bookable person. `is_active` stops new bookings without deleting history. |
| `WorkingHours` | Weekly hours in clinic time, several blocks per day allowed (e.g. 09:00–13:00 and 14:00–17:00 = lunch break). |
| `Patient` | Who books. |
| `Appointment` | One visit of one or more 30-minute slots. Status: `held` → `booked` → `cancelled`, or `held` → `released` / `expired`. |
| `SlotClaim` | One row for each 30-minute slot an appointment occupies. This is where double booking is blocked. |
| `AppointmentEvent` | Append-only history of every hold, booking, move and cancellation. |

Slots are **not stored**. They are calculated from `WorkingHours` on each request, so a
change to a doctor's hours applies immediately and no job has to pre-create slots.

### How a booking works: the 15-minute hold

When a patient clicks a time, it is **held for 15 minutes** while they register.
Nobody else sees it or can take it during that time.

```mermaid
sequenceDiagram
    actor A as Patient A
    actor B as Patient B
    participant API
    participant DB as PostgreSQL

    A->>API: GET /doctors/1/availability?date=…
    API-->>A: 10:00 is free
    A->>API: POST /holds {doctor 1, 10:00}
    API->>DB: claim slot 10:00
    API-->>A: 201 held · hold_token · expires in 15 min
    B->>API: GET /doctors/1/availability?date=…
    API-->>B: 10:00 not listed
    Note over A: registers (POST /patients)
    A->>API: POST /appointments {hold_token, patient_id}
    API-->>A: 201 booked
```

- **Confirmed in time:** the hold becomes the booking, with the same id and the same time.
- **Not confirmed within 15 minutes:** the time shows as free again straight away. If the
  patient confirms late and nobody took the time meanwhile, the booking still goes through.
  If it was taken, they get `409 HOLD_EXPIRED` with a clear message.
- **Patient backs out:** `DELETE /holds/{token}` frees the time immediately.
- **Two people click the same time in the same instant:** the database lets exactly one
  claim succeed. The other is told at once (`409 SLOT_HELD`), before typing anything.
- No background job is needed: expired holds are ignored by availability and tidied up the
  next time someone tries to use that slot.

### Appointments longer than 30 minutes

Doctors work in 30-minute slots. An appointment can be **30 minutes or longer**, in steps
of 30 (30, 60, 90, 120, 150 …). There is no fixed maximum: the limit is the doctor's
working hours, because an appointment must fit inside one working block. A longer
appointment **claims only the 30-minute slots it covers**, so it never takes the whole
day and the slots around it stay bookable:

```mermaid
gantt
    title Dr. Otieno, Tuesday: one 2-hour booking
    dateFormat HH:mm
    axisFormat %H:%M
    section Morning block
    Free             :done, 09:00, 1h
    Patient A, 2 hours = 4 slot claims :crit, 10:00, 2h
    Free             :done, 12:00, 1h
    section Lunch
    Not working      :13:00, 1h
    section Afternoon block
    Free             :done, 14:00, 3h
```

| Rule | Result |
|---|---|
| 2-hour booking at 10:00 | Claims 10:00, 10:30, 11:00, 11:30. 09:00, 09:30, 12:00, 12:30 stay free. |
| Someone tries 11:30 | `409 SLOT_TAKEN`, because 11:30 is one of the four claimed slots. |
| 90 minutes at 12:00 | `400 OUTSIDE_WORKING_HOURS`, because it would run into lunch. |
| 3 hours at 14:00 | Fits the whole afternoon block (14:00–17:00); the morning stays free. |
| 4½ hours at 09:00 | `400 OUTSIDE_WORKING_HOURS`, because it is longer than the morning block. |
| `GET …/availability?date=…&duration_minutes=120` | Only lists start times where all 4 slots are free and inside one working block. |
| Cancel the 2-hour booking | All 4 slots become free. |

### Key decisions

1. **Double booking is blocked by the database.** `SlotClaim` has a partial unique index:
   `UNIQUE (doctor_id, start_at) WHERE is_active`. Code checks first to give a friendly
   message, but if two requests race past that check, PostgreSQL accepts only one; the
   other gets a clean `409`, never a crash. A second index stops one patient from being
   in two appointments at once.
2. **Nothing is deleted.** Cancelling, releasing or expiring marks the claims inactive.
   The slot frees up and the history stays, which matters for health records.
3. **Reschedule moves the same appointment.** The same checks as a new booking, the same
   length, the same id; old slots are freed and new ones claimed in one transaction.
4. **Row locking.** Cancel, reschedule and confirm lock the appointment
   (`SELECT … FOR UPDATE`), so two changes to one appointment can't interleave.
5. **Time zones.** Stored in UTC; working hours, input without an offset, and all output
   use clinic time, `Africa/Nairobi`.
6. **Stable error codes.** Every error has a code that never changes (`SLOT_TAKEN`,
   `SLOT_HELD`, `HOLD_EXPIRED`, …). Status codes: `400` invalid request, `404` not found,
   `409` conflicts with the current state.

### Requirement decisions

| Question | Decision |
|---|---|
| Authentication | Out of scope; `patient_id` is sent in the request. |
| Appointment length | 30 minutes or longer, in 30-minute steps; no fixed maximum, but it must fit inside one working block. |
| Hold length | 15 minutes (`CLINIC_HOLD_MINUTES`). |
| How soon / how far ahead | At least 1 hour ahead (bonus rule), at most 90 days ahead. A valid hold keeps its time even if the 1-hour mark passes while the patient registers. |
| Start times | On :00 or :30 only. |
| Past date, day off, inactive doctor | `200` with an empty `slots` list. |
| Cancel | Reason required. Only confirmed bookings that haven't started. |
| Reschedule | Same doctor, same length; target time is validated like a new booking. |
| Same patient, overlapping times | Not allowed (`409 PATIENT_DOUBLE_BOOKED`). |
| `GET /patients/{id}/appointments` | Booked, not yet started, soonest first. |

---

## 2. API

| Method & path | Purpose | Success | Errors |
|---|---|---|---|
| `GET /doctors/{id}/availability?date=YYYY-MM-DD[&duration_minutes=60]` | Free start times | 200 | 400, 404 |
| `POST /holds` | Hold a time for 15 min while the patient registers | 201 | 400, 404, 409 |
| `DELETE /holds/{token}` | Give a held time back | 204 | 404, 409 |
| `POST /appointments` | Book: confirm a hold **or** book doctor + time directly | 201 | 400, 404, 409 |
| `PATCH /appointments/{id}/cancel` | Cancel with a reason; all its slots free up | 200 | 400, 404, 409 |
| `PATCH /appointments/{id}/reschedule` | Move to a new time | 200 | 400, 404, 409 |
| `GET /patients/{id}/appointments` | Upcoming appointments, soonest first (bonus) | 200 | 404 |
| `GET /doctors` · `GET/POST /patients` · `GET /appointments/{id}` · `GET /health` | Supporting endpoints | 200/201 | |

```bash
BASE=http://localhost:8000

curl "$BASE/doctors/1/availability?date=2030-01-08"

# Website flow: hold, register, confirm
curl -X POST "$BASE/holds" -H 'Content-Type: application/json' \
  -d '{"doctor_id": 1, "start_at": "2030-01-08T10:00:00+03:00", "duration_minutes": 60}'
curl -X POST "$BASE/appointments" -H 'Content-Type: application/json' \
  -d '{"hold_token": "<token from above>", "patient_id": 1, "reason": "Check-up"}'

# Direct booking (e.g. reception desk)
curl -X POST "$BASE/appointments" -H 'Content-Type: application/json' \
  -d '{"doctor_id": 1, "patient_id": 2, "start_at": "2030-01-08T14:00:00+03:00"}'

curl -X PATCH "$BASE/appointments/1/reschedule" -H 'Content-Type: application/json' \
  -d '{"start_at": "2030-01-09T09:00:00+03:00"}'
curl -X PATCH "$BASE/appointments/1/cancel" -H 'Content-Type: application/json' \
  -d '{"reason": "Feeling better"}'
```

Example error:

```json
{"error": {"code": "SLOT_HELD",
           "message": "Another patient is completing a booking for this time. Please choose a different time.",
           "details": {"doctor_id": 1, "start_at": "2030-01-08T10:00:00+03:00"}}}
```

Seed data: 5 doctors with different schedules (ids 1–5) and 3 patients (ids 1–3).

---

## 3. Running locally

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python manage.py migrate
python manage.py seed_clinic
DJANGO_DEBUG=true python manage.py runserver    # → http://localhost:8000/docs
```

This uses SQLite and needs nothing else installed. To run against PostgreSQL, set
`DATABASE_URL=postgres://user:pass@host:5432/db`, or start the full stack with
`docker compose up --build` (Docker Desktop must be running).

## 4. Tests

```bash
pytest --cov
```

About 100 tests, ~98% coverage. Time is frozen in tests so "past", "within 1 hour" and
"hold expired" are deterministic. Covered: availability (lunch breaks, held and booked
slots, durations), every booking rule, holds (create, confirm, expire, late confirm,
release), long appointments (2 h, 3 h, a full block, and ones too long to fit), cancel, reschedule, the patient list, and database
constraints. Three race tests (8 simultaneous holds, 8 simultaneous bookings, and an
overlapping 2-hour vs 30-minute request) need real PostgreSQL, so they run in CI.

---

## 5. Deployment & CI/CD

Hosted on **Render**: one Docker web service plus one managed PostgreSQL database, both
defined in [render.yaml](render.yaml).

```mermaid
flowchart LR
    PR["Pull request<br/>to main or develop"] --> T["Lint & test job<br/>ruff · black · migrations check<br/>pytest on PostgreSQL 16 · docker build"]
    M["Merge to main"] --> T2["Lint & test job"] --> D["Deploy job<br/>call Render deploy hook"] --> S["Smoke test<br/>wait until /health shows<br/>this commit, then GET /doctors"]
```

- **Every pull request** runs lint, the migration check, the full test suite on
  PostgreSQL (including the race tests) and a Docker build.
- **Merging into `main`** runs the same tests and, only if they pass, triggers the
  Render deploy hook. Render's own auto-deploy is off, so untested code never ships.
  The pipeline then waits until `/health` reports the new commit and checks `/doctors`.
- On start, the container runs migrations and the (idempotent) seed, then Gunicorn.

Setup: create the Render Blueprint from this repo, then in GitHub → Settings → Secrets
and variables → Actions add the secret `RENDER_DEPLOY_HOOK_URL` and the variable
`PRODUCTION_URL`.

---

## 6. AI reflection

**1. What did I use AI for?**
- Researching Savannah Informatics' public site and GitHub to match the team's
  conventions (Django/DRF and Go services, pytest, black, GitHub Actions, error codes).
- Section 1: drafting the data model and comparing ways to stop double booking.
- Section 2: writing first drafts of the models, services, API and tests, which I ran,
  read and questioned.
- Section 3: drafting the Dockerfile, `render.yaml` and the GitHub Actions workflow.
- Explaining the system back to me step by step with diagrams so I could check it.

**2. An AI suggestion that improved the work.**
I asked how to guarantee two patients can never book the same slot in Django and
PostgreSQL. It suggested a partial unique index on active claims instead of only checking
in Python, where two requests can both pass the check. That made double booking
impossible at the database level, and the same idea extended cleanly to longer
appointments (one claim per 30-minute slot) and to holds.

**3. Where AI was wrong or incomplete, and how I caught it.**
- **No hold.** The AI's first design was "first to press Book wins, the other gets a 409".
  I pictured a patient filling in their details and then being told the time was gone,
  and decided that was a bad experience. I had it add the 15-minute hold.
- **Longer appointments.** The first version assumed every appointment is exactly
  30 minutes. I asked what happens if a patient needs 2 hours, and the design changed to
  one slot claim per 30 minutes so the slots around a long appointment stay bookable.
  The AI then capped appointments at 2 hours, which I hadn't asked for; I had the cap
  removed so any length in 30-minute steps works, limited only by the doctor's hours.
- **Docker.** It tried to run the PostgreSQL tests in a Docker container while Docker
  Desktop wasn't running, and the run hung for minutes. When I asked why, we added a
  5-second database connection timeout so it now fails fast with a clear error.
- **A PostgreSQL-only bug.** After adding holds, a hold has no patient yet, so the code
  that locks an appointment row while joining the patient became an outer join, and
  PostgreSQL refuses `SELECT … FOR UPDATE` on an outer join. All tests passed locally on
  SQLite (which ignores row locks); the CI pipeline, which runs on real PostgreSQL,
  failed 18 tests. The fix locks only the appointment row (`select_for_update(of=("self",))`).
  This is why CI tests against the same database as production.
- **Wrong test expectations.** Some generated tests expected the wrong result (for
  example, missing that 09:00–11:00 fits before an 11:00 booking). Running the suite
  caught them, and the expectations were fixed, not the code.

**4. Two decisions I made without AI.**
- **Django REST Framework.** I interned at Savannah Informatics on the backend and worked
  in Django. The team still runs Django while moving to Go, so I chose the stack I can
  defend line by line, and asked for the business rules to be kept independent of Django
  so the service can move to Go without a redesign.
- **The 15-minute hold and longer appointments.** These came from thinking as a patient
  and as a clinic, not from the code: a patient shouldn't lose a time while typing their
  name, and a doctor's longer consultation must block exactly the slots it uses and no
  more. I also chose Render because I already use it and it gives a free managed
  PostgreSQL without AWS's setup.
