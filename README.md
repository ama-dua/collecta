# Collecta

Dues collection for association treasurers: member rosters, dues
years with per-member rates, partial payments, arrears, member
statements, and a per-year budget with a fund balance.

Built for the treasurer's real job — modeled on a women's ministry
group of ~30 members paying $15/month ($180/year), with a $150
upfront annual rate for members who pay the year at once.

## Run locally

```bash
cd ~/workspace/collecta
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python seed_demo.py        # optional demo data
.venv/bin/python app.py              # http://127.0.0.1:5000
```

Demo login after seeding: **demo@collecta.app / demo1234**
(the demo association, members, payments and budget are invented).

Without seeding, open the site and sign up for a treasurer account.

## Tests

```bash
.venv/bin/python -m pytest tests/ -q
```

`COLLECTA_TODAY=YYYY-MM-DD` pins "today" for the dues math
(tests use it; handy for demos too).

## How dues work

- A **dues year** has a rhythm: a monthly amount (standard total =
  monthly × 12) or a single annual amount, plus an optional
  **upfront rate**.
- Each member's rate is one of: **standard**, **upfront**, or a
  **custom total** (per-member override — e.g. $150 instead of $180).
  Upfront and custom totals are due in full from January 1.
- **Expected-to-date** for monthly members accrues one month at a
  time; arrears = expected-to-date − paid (never below 0).
- Overpayment floors the balance at $0 and reads **Paid in full**.
- Payments and expenses can always be edited or deleted — the
  standing and budget totals adjust immediately.

## Budget

Each dues year has its own budget: categories with planned amounts,
and expenses recorded against them. The budget page shows, per
category, budgeted / spent / remaining (flagged when over budget),
and a fund summary: dues collected − expenses = balance on hand.
Deleting a category keeps its expenses, shown as Uncategorized.

## Social sign-in (Google / Apple)

Optional and configured purely by environment variables. A
provider lights up — buttons on the login and signup pages, plus
its routes — only when **all** of its variables are set, so Google
can go live before Apple is ready.

| Provider | Variables |
|---|---|
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` |
| Apple | `APPLE_CLIENT_ID` (the Service ID), `APPLE_TEAM_ID`, `APPLE_KEY_ID`, `APPLE_PRIVATE_KEY` (full contents of the .p8 file; literal `\n` escapes are accepted) |

Redirect URIs to register with each provider:

- Google: `https://<your-domain>/auth/google/callback`
- Apple: `https://<your-domain>/auth/apple/callback`
  (Apple's callback is a **POST** with `response_mode=form_post`;
  Apple also requires a public HTTPS domain — no localhost.)

How accounts resolve on a social sign-in: a known provider
identity logs its account in; otherwise a verified provider email
matching an existing account links the identity to it (one
account, password + social both work); otherwise a new account is
created with the provider email (Apple private-relay addresses
count — whatever Apple returns is the account email). Apple sends
the user's name only on the first authorization; it is stored
then and never required again. Social-only accounts have no
password. An email a provider explicitly marks unverified never
matches or creates an account.

**Existing databases:** `user.password_hash` is nullable for new
databases, but `db.create_all()` does not alter an existing table.
Before social sign-in can create accounts against an existing
database, drop the NOT NULL once, e.g. on Postgres:
`ALTER TABLE "user" ALTER COLUMN password_hash DROP NOT NULL;`

## Deploy notes (later)

Same pattern as Gifty's other apps (Render + Postgres):

- Web service: `gunicorn app:app`, Python 3.12.
- Env vars: `DATABASE_URL` (Render Postgres; `postgres://` URLs are
  normalized in app.py), `COLLECTA_SECRET_KEY` (long random string).
- SQLite is used automatically when `DATABASE_URL` is unset.
- Tables are created on boot (`db.create_all()`); when the schema
  starts changing after real data exists, switch to migrations
  (Flask-Migrate/Alembic) before the first schema change ships.
