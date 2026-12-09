# Digital Khata - credit & payment ledger for Kirana shops

Flask + SQLite (local) or Supabase Postgres (production). Every file is in ONE folder (no sub-folders): templates (*.html), style.css and script.js sit next to app.py.

## Run locally
    pip install -r requirements.txt
    python app.py                    # http://127.0.0.1:5000
    flask --app app seed-demo        # optional demo shop: demo@khata.test / demo1234
    python test_app.py               # run the automated tests
    TEST_PG_SHIM=1 python test_app.py   # same tests through the Postgres code path (SQLite-backed fake driver)

## Connect Supabase (read this carefully)
The app is a server-side Flask app, so it talks to Supabase through a normal Postgres connection, NOT through the
publishable (anon) key. That key is meant for browsers; using it here would force you to open the tables to the public.
The tables are created with Row Level Security ON and no policies, so the publishable key can access nothing. Good.
1. Supabase Dashboard > Connect > copy the **Session pooler** connection string and put your database password in it.
2. Set it as the `DATABASE_URL` environment variable on your host (see `.env.example`). Also set `SECRET_KEY`.
3. Start the app. It creates all tables on first start (or paste `supabase_schema.sql` into the SQL Editor yourself).
4. Open `/healthz` - it must say `ok postgres`. If it says `ok sqlite`, DATABASE_URL was not picked up.
Without DATABASE_URL the app silently uses a local SQLite file - on most hosts that file is erased on every redeploy.

## Deploy
- Any host with Python (Render, Railway, Heroku-style, VPS): start command is in `Procfile`
  (`gunicorn app:app`). Keep ONE worker with SQLite; with Supabase you may add workers (login throttling is per-process).
- Docker: `docker build -t khata . && docker run -p 8000:8000 -v khata_data:/data khata`
- Environment variables:
  - SECRET_KEY        set a long random value in production (otherwise secret.key is generated next to the DB)
  - DATABASE_URL      Supabase Postgres connection string (see above); SUPABASE_URL + SUPABASE_DB_PASSWORD also work (IPv6 only)
  - DATABASE_PATH     SQLite only: put the file on a persistent disk (default: digital_khata.db next to app.py)
  - COOKIE_SECURE=1   set when served over HTTPS (do this)
  - TRUSTED_PROXY=1   set behind a reverse proxy so login throttling sees real client IPs
  - ALLOW_REGISTER=0  close public sign-up after you create your account
- The FIRST account registered (id 1) is the only one allowed to download the full DB backup.
- SQLite: back up the DB file regularly (Settings > Download backup). Supabase: use its dashboard backups.

## How the money logic works
- Amounts are stored as integer paise. Balance = opening balance + credits - payments (+/- adjustments).
- Entries are never edited or deleted. Mistakes are fixed with a REVERSAL entry; the original stays visible, struck through.
- Overdue uses oldest-due-first allocation: payments clear the earliest-due credit first. Computed on the fly (no stored
  allocation table that could drift out of sync). The opening balance is due `default due days` after the customer is added.
- Overpayment needs confirmation and is shown as "Advance".
- Reminders: WhatsApp click-to-chat (wa.me) and the phone's SMS app (sms: link). Nothing is sent automatically;
  mark a reminder "Sent" yourself. A reminder to the same customer is blocked inside the cooldown window (default 24h).

## Not included (be honest about scope)
Automatic WhatsApp/SMS API sending, staff accounts, shop logo upload, database restore screen, PDF for reports
(use Print / Save as PDF; statements have a real PDF), password reset by email, a test against a real Postgres server (the Postgres path was only tested through a fake driver).
