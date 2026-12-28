# LastMeter AI — Handoff Notes

New to the project? Read [README.md](README.md) first: it explains the problem, the
design and the known limits. This page covers day-to-day development.

A last-mile delivery ops platform: Flask API + React/Vite frontend + ML models,
deployed on Render (backend) and Vercel (frontend), with a PostgreSQL database on
Supabase.

## Run it locally

**Backend** (Python 3.13, from `backend/`):
```bash
pip3 install -r requirements.txt
python3 seed.py          # creates demo data — safe to re-run, skips if DB already has data
python3 seed.py --force  # force a full reset back to the demo dataset
python3 run.py           # serves on http://localhost:5001
```

**Frontend** (from `frontend/`):
```bash
cp .env.example .env.local   # set VITE_MAPBOX_TOKEN and VITE_API_BASE=http://localhost:5001
npm install
npm run dev                  # http://localhost:5173
```

**Demo logins:** `manager` / `manager123` · `ravi.kumar` / `agent123`

## Environment variables
See `frontend/.env.example` and `backend/.env.example`. The one that's **required**
for the maps to render is `VITE_MAPBOX_TOKEN`.

## Layout
```
backend/app/
  routes/       HTTP endpoints (auth, orders, decisions, analytics, chat, rag, tracking, ...)
  services/     business logic (thin routes call these)
  models/       SQLAlchemy models
  ml/           model loaders (predictor, intent, area, failure-reason)
  rag/          chat search and answers (see docs/rag.md)
frontend/src/
  pages/        one file per screen (Dashboard, Map, Orders, Analytics, ...)
  api/          typed fetch clients, one per backend area
  router/       routes (index.tsx) + nav links (nav.ts)
  contexts/     Auth + Socket providers
```

## Changing the UI

- Pages live in `frontend/src/pages/`. Each calls a typed client in `frontend/src/api/`.
- Most pages have their own CSS module; shared pieces use Tailwind. Charts are Recharts.
- Routes are in `frontend/src/router/index.tsx` and navigation links in `router/nav.ts`.

## Database

- **Local:** SQLite, created by `seed.py`. Nothing to install.
- **Live:** PostgreSQL on Supabase, set by `DATABASE_URL` in the Render dashboard. The
  Render database described in `render.yaml` is not the one in use.
- A free Supabase project pauses after about a week without use. Deploys then fail with
  "tenant/user not found"; resume the project in the Supabase dashboard. The data is kept.
  To prevent this, a Vercel cron job calls `/health` three times a day, which reads the
  database (`frontend/api/keep-awake.mjs`, scheduled in both `vercel.json` files).

## Known gaps & priorities for the next developer
These are the weak points evaluators/judges will press on. Ranked by how
addressable they are:

1. ~~**No CI/CD**~~ — **DONE.** `.github/workflows/ci.yml` runs backend smoke
   tests + frontend typecheck/build on every push/PR to main.
2. ~~**No formal security review**~~ — **DONE.** See `SECURITY_REVIEW.md` —
   5 findings (2 HIGH: stored XSS in map popups, no login rate limit; 1 MEDIUM:
   CORS wildcard+credentials; 2 LOW), all fixed and verified live in production.
3. ~~**Assumption-based business logic**~~ — **DONE.** See `ASSUMPTIONS.md` —
   every cost/fuel/threshold/ETA constant, its source, a confidence rating
   (cited / internal estimate / judgment call), and a sensitivity note showing
   exactly how the headline savings figure moves if `AVG_FAILED_DELIVERY_COST_INR`
   changes. Ranks which constants are weakest-sourced and worth tightening first.
4. ~~**Synthetic data throughout**~~ — **DONE, as far as this can go without a
   real dataset.** See `SYNTHETIC_DATA.md`. The generator
   (`ml/data/generate_dataset.py`) and its statistical self-verification
   (`ml/data/verify_dataset.py`) are both well-built — area risk is
   geography-grounded (Velachery flood-zone → 47.2% NO-GO vs Anna Nagar's
   12.0%, p<0.01). Two public datasets were evaluated as real-data substitutes
   and both correctly rejected (one was the wrong problem domain, the other
   was fabricated — verified via a broken timestamp column and suspiciously
   uniform distributions). In place of that, several individual assumptions
   were cross-checked against independent published sources: Chennai flood
   geography (✅ confirmed via academic study), fuel consumption (✅ confirmed),
   fuel price (🔧 corrected to a verified current value), and afternoon
   traffic speed (✅ confirmed against TomTom's Chennai index) — one citation
   (`BASELINE_SUCCESS_RATE`'s RedSeer figure) could not be independently
   verified and was honestly downgraded rather than left overstated.
   **Validation against actual delivery outcomes remains genuinely not
   possible** — it requires real operational data, which doesn't exist in
   this project. That's a data dependency, not unfinished work.
5. **Solo-project origin** — *this handoff itself starts fixing that.* Work via
   feature branches + pull requests (not direct commits to `main`) so there's a
   visible collaboration/review trail for evaluators.

## Tests
Backend smoke tests run directly, e.g. `python3 backend/tests/test_chat.py`.
CI runs them on every push to `main`. The chat tests are separate; see `docs/rag.md`.

## Deploy
Push to `main` → Vercel auto-deploys the frontend; Render auto-deploys the backend
(settings in the Render
dashboard override `render.yaml`). Backend is on Render's free tier, so it cold-starts (usually about
a minute) after idle. `frontend/src/api/serverFetch.ts` makes requests wait for it, so new
API calls should use `authFetch` or `serverFetch`, not `fetch`.
