# Section 4: AI Reflection

> ⚠️ **Before you submit, rewrite this file in your own words.** Savannah says honesty matters more
> than the answer. Everything below is a factual record of how the AI (Claude Code) was used to build
> this repo. Keep what's true for you, add what you did yourself (reviewing, testing, deploying,
> changing things), and **answer Q4 yourself**. Only you know which decisions were yours. Delete
> this box when done.

## 1. What did I use AI for across the four sections?

- **Context research (before Section 1):** had the AI read Savannah Informatics' public website and
  its open-source GitHub org (`savannahghi`) to align with the team's conventions: Django/DRF and
  Go services, pytest + black + pre-commit, GitHub Actions "lint and tests", stable error-code
  packages, layered (domain / use-case / presentation) services.
- **Section 1 (design):** generating and pressure-testing the data model; comparing ways to prevent
  double booking (app-level check vs. row locks vs. a slot table vs. a partial unique index);
  drafting the README's design and trade-off sections.
- **Section 2 (API):** scaffolding the Django project and writing most of the first draft of the
  models, service layer, serializers, views and test suite, which I then ran, read and reviewed.
- **Section 3 (CI/CD):** drafting the Dockerfile, `render.yaml` blueprint and GitHub Actions workflow,
  including the post-deploy check that waits for the new commit SHA on `/health`.
- **Section 4:** a first factual draft of this file, which I then edited.

## 2. One example where an AI suggestion improved the work

- **Prompt (paraphrased):** _"Patients must never be able to book the same slot. How do I guarantee
  that under concurrent requests in Django + Postgres, and how do I make cancelled slots bookable
  again without deleting the appointment?"_
- **Suggestion:** a **partial unique constraint**,
  `UNIQUE (doctor_id, start_at) WHERE status = 'booked'`, with the friendly "is it taken?" check kept
  only for nice error messages, and the `IntegrityError` from a lost race translated into the same
  `409 SLOT_TAKEN`.
- **Why it was better than the obvious approach:** a check-then-insert in Python has a race window. The
  constraint makes double booking impossible at the database level, and because it only covers
  `booked` rows, cancelling frees the slot while keeping the cancelled record for history.
  It is proven by a test where 8 threads book the same slot on PostgreSQL and exactly 1 wins.

## 3. One example where AI output was wrong or incomplete, and how I caught it

Real examples from this build (pick the one you observed, or replace with your own):

- **Wrong assumption about the environment:** the AI tried to run the concurrency test against a
  PostgreSQL container on my machine, but Docker Desktop wasn't running. Instead of failing fast,
  the command hung until a 5-minute timeout. Caught by watching the run; fixed by keeping SQLite
  for quick local runs and running the PostgreSQL-only tests in CI, where a Postgres service is
  guaranteed.
- **Misplaced responsibility:** the first draft put query-string date parsing (`?date=`) inside
  the booking *service*. That's HTTP input validation, so it was moved into a DRF serializer,
  which also gave field-level error messages for free and kept the service layer
  framework-agnostic.
- **Lint/quality gaps:** the first pass of generated code failed `ruff` (overlong lines and a
  convoluted one-liner in the exception handler) and `black --check`. Caught by running the same
  lint step that CI runs; the exception-handler line was simplified rather than just reformatted.
- **Incomplete test coverage:** the first test run showed ~93 % coverage, with no tests for
  `WorkingHours` validation, the generic error envelope (e.g. 405) or the seed command. Caught
  from the coverage report; tests were added, which pushed it to ~98 %.

## 4. Two decisions I made without AI, and why I trusted my own judgment

> ✍️ **Fill this in yourself.** It has to be genuinely yours. Prompts to help you think:
>
> - **Framework choice (Django REST Framework over Go/FastAPI):** you interned at Savannah on the
>   backend and used Django there; you know their codebase still runs on it while new services move
>   to Go. Did you pick DRF because you can defend every line in a review? Would you port it to Go
>   next, and how?
> - **A product rule from section 4 of the README** you decided from experience. For example:
>   requiring a cancellation reason, not allowing reschedules to a different doctor, blocking a
>   patient from double-booking across doctors, or returning an empty list (not an error) for days
>   with no availability. Why did you trust your judgment? (domain knowledge, user empathy, what
>   you saw at Savannah, etc.)
> - Anything you **changed or rejected** from the AI's output after reviewing it.

1. _Decision:_ …
   _Why I trusted my judgment:_ …

2. _Decision:_ …
   _Why I trusted my judgment:_ …
