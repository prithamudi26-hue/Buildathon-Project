# Dawa Diary backend (TEST DATA ONLY)

FastAPI + SQLAlchemy (SQLite for the demo, Postgres/Supabase-ready) + Geniffy memory.
Built against your frontend's real `api.ts` / `types.ts` (see "Contract decisions").

## Run
```bash
cd dawa-diary-backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # then edit it (Windows: copy)
uvicorn main:app --reload --port 8000                  # refuses to start if GENIFFY_API_KEY is missing
pytest -q                                              # 66 tests (fake Geniffy, no internet needed)
```
First start seeds Papa / Mummy / Dadi (copied from your frontend's demo data). `python seed.py --with-memory`
additionally writes a few test notes to the REAL Geniffy.

Point the frontend at it: in the frontend project create `.env.local` with `VITE_API_BASE_URL=http://localhost:8000`
(deployed: your https URL, no trailing slash) and restart `npm run dev`. Apply `frontend_patch/api-timeouts.patch`
(`git apply` or `patch -p1`) so scan / explain / summary may take longer than 3.5 s.

## What each file does
| File | Purpose |
|---|---|
| `main.py` | Starts the app, CORS (only `FRONTEND_ORIGIN`), `/health`, adds header `X-Dawa-Backend: real`, seeds on first start |
| `memory.py` | The ONLY file that talks to Geniffy. 4 public functions: `space_for`, `recall`, `remember` (also `correct` via `replaces=`), `forget` |
| `db.py` / `models.py` | Database connection / all 17 tables |
| `auth.py` | Bearer-token -> user, the 403 ownership rule, rate limiter |
| `schemas.py` | Validation of everything the frontend sends |
| `routers/*.py` | One file per area (family, patients/home, allergies, visits, medicines, prescriptions, reports, ai, doctor, access, appointments, memory_api, emergency+SOS, pharmacy) |
| `services/clash.py` + `data/clash_data.json` | Deterministic allergy / interaction / duplicate checks (no AI) |
| `services/ai_explain.py` | /ai/explain with 7 safety layers and the fixed disclaimer |
| `services/scan.py` | Image check + EXIF strip + vision model + frequency/brand normalising |
| `services/access.py` | OTP / link creation, hashing, lock-out, access log |
| `services/summary.py` | Doctor summary from stored facts only (no AI) |
| `services/scoring.py` | Dose schedule, wellness score, weekly report |
| `seed.py` | Test data |
| `tests/`, `test_memory.py` | pytest suites |

## Contract decisions (from reading your frontend)
* No JWT login: the app sends `Authorization: Bearer demo-patient-bearer-token-2026` (seeded family) - any other
  `demo-patient-*` token is a new EMPTY user, which gets 403 on the seeded family. Patient ownership is checked from the
  path / body / query id; the `X-Patient-Id` header is used where nothing else names the patient (scan, access log, appointments).
* Doctor access returns the summary directly (the frontend keeps no doctor token). Invalid/expired/revoked/locked = HTTP 200 `{"valid":false}`.
* `DELETE /memory/{id}` = "erase all remembered health context" (Geniffy + local memory index) and KEEPS visits, medicines,
  allergies. Add `?erase_records=true` for a full wipe.
* Extra endpoints the app does not call yet: `POST /medicines/{id}/dose-change`, `PUT /emergency/{id}/visibility`.
* The emergency card returns only Severe allergies and hides fields the patient switched off.

## Deploy (Render or Railway)
1. Push to GitHub (`.env` is git-ignored). Use a **Supabase/Postgres** `DATABASE_URL` (add `psycopg[binary]` to requirements) - SQLite
   files and `private_uploads/` vanish on free hosts when they restart. (Postgres is untested here.)
2. Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT --proxy-headers`
3. Environment variables: `GENIFFY_API_KEY`, `ANTHROPIC_API_KEY`, `DATABASE_URL`, `FRONTEND_ORIGIN=https://<your-frontend>`,
   `APP_SECRET` (long random), `DEMO_MODE=true` for the judge demo (OTP shown on screen, SMS simulated), `GENIFFY_TIMEOUT_SECONDS=2.5`.
4. Frontend: set `VITE_API_BASE_URL=https://<your-backend>` in its host's environment settings and rebuild (Vite bakes it in at build time).
Render/Railway terminate HTTPS for you; use only the https URL.

## Not built yet / known limits
* Not implemented: signed-URL access to stored scan images (images are stored privately and not served at all), the optional
  "AI suggested - verify" second-opinion clash layer, Part 3 extras (missed-dose family alert, abnormal-value trend, refill reminder, weekly PDF),
  the 120-150 word target for the summary.
* Memory writes made while Geniffy is down stay local and are not replayed later.
* Rate limiter and explain cache live in process memory (reset on restart, not shared between servers).
* Scan and explain were tested with the model call mocked; I have not run them with a real Anthropic key. The model names in `.env.example` are configurable.
* Geniffy: the Bearer auth header and the reply format are assumptions until you run the live check in `CURL_TESTS.md`.
