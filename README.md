# LastMeter AI

**Decides whether a delivery should be attempted at all, before planning how to get there.**

Live site: https://lastmeterai-lq6p.vercel.app (the backend sleeps when idle, so the first load can take a minute or two; the page says so and then loads by itself)

New to the project? Read this page from top to bottom. It describes what the code does today. Several older documents describe earlier plans; see [Which documents to trust](#which-documents-to-trust).

## The problem

"Last mile" is the final step of a delivery, from the local hub to the customer's door. Many of these trips fail because of heavy rain, evening traffic, or a customer who isn't home. A failed trip still costs fuel and the agent's time, and the parcel has to go out again.

Route planners answer "what is the fastest way there?" They assume the trip is worth making.

## The idea

LastMeter AI adds a decision before the route. For every order it:

1. predicts the chance that the delivery will succeed,
2. says **GO** or **NO-GO**,
3. shows which factors pushed the decision and by how much,
4. suggests another time if the answer is NO-GO.

A manager can then postpone or reassign the order before anyone has set off. What sets the project apart is the combination: a decision made before routing, an explanation with every decision, and a chat assistant that answers from the company's own rules and records.

## Who uses it

| Person | What they can do |
|---|---|
| **Manager** | Sees every area. Creates and edits orders, uploads them in bulk, manages agents, and uses the live map, reports, analytics and chat. |
| **Agent** | Sees only their own area. Follows an optimised route, updates order status, and checks earnings and chat. |
| **Customer** | Needs no login. Opens a signed tracking link to follow a delivery and rate it. |

## How a GO / NO-GO decision is made

This runs when an order is created, and again when a detail that affects the result is edited. The code is in `backend/app/services/decision_service.py`.

1. **Get the weather** at the address from OpenWeatherMap.
2. **Turn the order into seven numbers** between 0 and 1:

   | Factor | Where the number comes from |
   |---|---|
   | Weather risk | Live weather |
   | Traffic impact | The time window (evening is worst) |
   | Customer history | A stand-in value; see [Known limits](#known-limits) |
   | Agent profit | Payment minus the estimated delivery cost |
   | Distance | Straight line from the city centre, capped at 15 km |
   | Time of day | The time window |
   | Package size | Small, medium or large |

3. **Predict** the chance of success with a Logistic Regression model.
4. **Decide.** 50% or more is GO; anything lower is NO-GO. The limit is the `GONOGO_THRESHOLD` setting.
5. **Score the risk** from 0 to 100, which is 100 minus the chance of success. Low is 0–30, medium 31–60, high 61–100.
6. **Explain.** Each factor gets a share of the decision, using the exact SHAP formula for linear models: weight × (value − average).
7. **Suggest a new slot** for a NO-GO, aimed at the factor that hurt most.
8. **Save and announce.** The decision is stored, logged and sent to managers' screens. The assigned agent is notified of a NO-GO.

**Two examples from the real model** (₹500 orders, customer with no phone number on file):

| Order | Chance of success | Decision | Biggest factor |
|---|---|---|---|
| Anna Nagar, clear sky, small parcel, morning | 99% | GO | Good weather |
| Velachery, heavy rain, large parcel, evening | under 1% | NO-GO | Weather (59% of the explanation), then traffic (16%) |

## How the parts fit together

```mermaid
flowchart LR
    B[Browser<br/>React on Vercel] -->|REST + live updates| F[Flask backend<br/>on Render]
    F --> P[(PostgreSQL<br/>on Supabase)]
    F --> M[ML models<br/>scikit-learn files]
    F --> R[Chat search<br/>ChromaDB + BM25]
    F --> W[OpenWeatherMap]
    F --> O[OSRM roads<br/>TomTom traffic]
    F --> G[Google Gemini]
    B --> X[Mapbox maps]
```

- **PostgreSQL holds the real data:** users, orders, decisions, notifications, chat history and the activity log.
- **ChromaDB holds a searchable copy** of the policy documents and recent decisions, for the chat only. It rebuilds itself, so losing it loses no data.
- **Socket.IO** pushes changes to open screens without a refresh.

## Tech stack, and why

| Part | Used | Why |
|---|---|---|
| Frontend | React 19, TypeScript, Vite, Tailwind and CSS modules | Typed components and fast builds |
| Maps and charts | Mapbox GL, Recharts | Turn-by-turn style map; charts for reports |
| Backend | Flask, Flask-SocketIO, SQLAlchemy | Same language as the ML code; the database can change without a rewrite |
| Database | PostgreSQL on Supabase (live), SQLite (local) | Live data survives deploys; nothing to set up locally |
| ML | scikit-learn | Small, fast and explainable; no deep learning needed for seven inputs |
| Chat | LangChain, ChromaDB, BM25, Gemini; optional Cohere and LangSmith | Finds the right source first, then writes the answer |
| Routing | OSRM, TomTom, nearest neighbour then 2-opt | Real road times, then a quick improvement of the stop order |
| Login | JWT, bcrypt, rate limiting | Hashed passwords; login attempts are limited |
| Hosting | Vercel (frontend), Render (backend) | Both deploy automatically from `main` |

Supabase is used only as a PostgreSQL host. Its login, storage and client library are not used, so moving to another host means copying the data and changing `DATABASE_URL`.

## The machine learning models

| Model | Job | Used by the app? | Result on test data |
|---|---|---|---|
| Logistic Regression | GO / NO-GO | **Yes, for every decision** | 92.8% accuracy |
| Random Forest classifier | Comparison for the model above | No, trained only to compare | 92.3% accuracy |
| Random Forest regressor | Failure rate by area and time, for the heatmap and Area Intelligence | Yes | R² 0.88, average error 3.2 points |
| TF-IDF + Logistic Regression | What a chat message is asking for | Yes | 98.6% accuracy* |
| TF-IDF + Logistic Regression | Sorts typed failure reasons into groups | Yes | 100% accuracy* |

\* Tested on sentences built from the same templates as the training data, so real wording will score lower.

How to read these numbers:

- **All training data is synthetic.** The scores show that the models learned the simulation, not that they predict real deliveries.
- **Compare 92.8% with 73.5%,** which is what you would get by always answering GO on the same 1,000 test orders.
- **It catches 81% of the true NO-GO orders,** and when it says NO-GO it is right 91% of the time.
- **Why Logistic Regression over Random Forest?** It scored slightly better here, and its explanations are exact.

The GO / NO-GO models learned from 5,000 generated orders across 20 Chennai areas. [SYNTHETIC_DATA.md](SYNTHETIC_DATA.md) explains how those were built.

## The chat assistant

Answers come from the project's own data rather than from Gemini's general knowledge:

- **Counts, rankings and look-ups** ("how many orders failed this week?") run fixed database queries, so the numbers are exact.
- **Policy and "why" questions** search the policy documents and past decisions by meaning (ChromaDB) and by keyword (BM25). Gemini then writes an answer with a citation for each claim.
- **Questions with no good source** are refused instead of guessed.
- **Agents** only get answers about their own area.

The details are in [docs/rag.md](docs/rag.md).

## Where things are

```
backend/app/
  routes/      API endpoints (thin; they call services)
  services/    Business logic: decisions, orders, routes, ETA, analytics, chat
  ml/          Loads the trained models and explains decisions
  rag/         Chat search and answers
  models/      Database tables
  sockets/     Live updates
frontend/src/
  pages/       One file per screen
  api/         One client per backend area
ml/
  data/        Data generator and its checks
  src/training/  Training scripts
  models/      Trained model files
  rag/docs/    Policy documents the chat reads
```

**To learn the code, read in this order:** `backend/app/models/order.py`, `backend/app/services/decision_service.py`, `backend/app/ml/predictor.py`, `backend/app/services/order_service.py`, `backend/app/services/route_service.py`, then `backend/app/rag/service.py`.

## Run it on your computer

You need Python 3.13 and Node 22. Use two terminals.

**Backend** (http://localhost:5001):

```bash
cd backend
pip3 install -r requirements.txt
cp .env.example .env      # then fill in the keys you have
python3 seed.py           # demo data; skipped if data already exists
python3 run.py
```

**Frontend** (http://localhost:5173):

```bash
cd frontend
cp .env.example .env.local   # then set VITE_MAPBOX_TOKEN and VITE_API_BASE=http://localhost:5001
npm install
npm run dev
```

Weather, traffic, SMS and Gemini all have fallbacks, so the app starts without those keys. The maps need a Mapbox token. Demo logins are in [HANDOFF.md](HANDOFF.md).

## Tests and deployment

- GitHub Actions seeds a database, runs the backend smoke tests, and type-checks and builds the frontend on every push to `main`.
- The chat tests are run by hand: `cd backend && python3 -m pytest tests/rag -q`. They need `requirements-dev.txt`.
- Pushing to `main` updates the live site.

## If the live site stops working

The site runs on free plans, so it sleeps and wakes. Try these in order:

1. **"Waking up the server" is showing.** Wait up to five minutes. This is normal after a quiet period.
2. **"The server isn't answering right now".** Open https://lastmeterai.onrender.com/health in the browser.
   - `"status": "ok"`: it works again, so reload the site.
   - `"status": "degraded"`: the database is paused. Sign in to Supabase, open the project and press **Resume project**. The data is kept.
   - Nothing loads after five minutes: sign in to Render, open the backend service, and choose **Manual Deploy → Restart service**.

To stop the database from pausing, Vercel opens `/health` three times a day (`frontend/api/keep-awake.mjs`). To check that this still works, open https://lastmeterai-lq6p.vercel.app/api/keep-awake; it should show `"ok": true`.

## Known limits

Know these before presenting the project:

- **No real delivery data.** Orders, customers and training data are all generated.
- **Customer history is a stand-in.** The score is worked out from the phone number, so it stays the same for each customer but does not reflect past deliveries.
- **Traffic in the decision is a fixed value per time window.** Live TomTom traffic is used only for routes.
- **The 120 demo orders have hand-written decisions.** The model runs on orders that are created or edited afterwards.
- **The figures from `/api/models` are placeholders** written by `seed.py`. Use the results in the table above, which come from the trained files.
- **New-slot suggestions use simple rules,** such as "try again in two days" for bad weather. They do not read a forecast.
- **The savings figures rest on assumptions,** such as ₹300 per failed delivery. [ASSUMPTIONS.md](ASSUMPTIONS.md) lists them all.
- **"Today" and "last 7 days" show 0 when no orders have been added recently.** The demo orders keep their original dates.
- **SMS and WhatsApp messages are simulated** unless Twilio keys are set.

## Which documents to trust

| Document | Status |
|---|---|
| This README, [HANDOFF.md](HANDOFF.md), [docs/rag.md](docs/rag.md) | Current |
| [ASSUMPTIONS.md](ASSUMPTIONS.md), [SYNTHETIC_DATA.md](SYNTHETIC_DATA.md) | Current |
| [docs/api/contract.md](docs/api/contract.md) | API reference; if it disagrees with `backend/app/routes/`, trust the code |
| [SECURITY_REVIEW.md](SECURITY_REVIEW.md) | A snapshot from July 2026 |
| [lastmeterai.md](lastmeterai.md) | The original plan. The database, maps, design and number of areas have changed since |
| [RAG_BUILD_PLAN.md](RAG_BUILD_PLAN.md) | The first chat design, replaced by `docs/rag.md` |
| [docs/progress.md](docs/progress.md), [docs/frontend-progress.md](docs/frontend-progress.md), [docs/ui/screen-blueprint.md](docs/ui/screen-blueprint.md) | Build history from July 2026 |
