# Advanced RAG — operations notes

Natural-language questions answered from two sources: the SOP policy docs in
`ml/rag/docs/`, and the GO/NO-GO decision log. Questions about one specific
order are answered from that order's own stored SHAP factors instead.

Entry points: `POST /api/rag/query`, the chat panel on both dashboards, and
the `/chat` page (any message the intent classifier can't place falls through
to RAG rather than a canned reply).

## How a question is answered

`service.py` runs these as a LangChain pipeline. Each step is a LangSmith span.

1. **Rewrite** (`rewrite.py`) — a follow-up ("what about Adyar?") becomes a full
   question using the last few turns. Only runs when the wording looks like a
   follow-up, because each rewrite spends a Gemini call. Without Gemini, missing
   filters are inherited from the previous question instead.
2. **Route** (`router.py`) — rules, not an LLM. Extracts order, agent, area,
   dates and decision, and resolves agent names to ids. `wording.py` holds what
   people call a status or the AI's decision ("not delivered yet", "rejected by
   the AI"), and `dates.py` reads the days, so every answer reads them the same way.
3. **Analytics** (`analytics.py`) — counts, rates and trends are answered by
   fixed SQL queries and a text template. No Gemini call, exact numbers.
   **Records** (`records.py`) — lists and look-ups work the same way: orders
   (by status, GO/NO-GO, risk, urgent, overdue, unassigned, area, agent, customer or date), one
   order in full, agents, alerts, activity, customer feedback, and which orders to reassign. These answers
   are never sent to LangSmith. Gemini sees one only as context for a follow-up
   question, with phone numbers, addresses, emails and links removed.
4. **Retrieve** (`retrievers.py`, `search.py`) — a named order is answered from
   its own stored SHAP factors. Anything else searches *both* indexes, each with
   vectors and BM25 keywords merged by reciprocal rank fusion. Role scope, area,
   agent, decision and dates are applied *before* ranking. An agent only ever
   sees their own area.
5. **Cutoff** — if nothing in either index is similar enough to the question, it
   is refused without calling Gemini. The floors were measured per embedding
   model; re-measure them (see Evaluation) if the model or corpus changes much.
6. **Rank** (`reranker.py`) — Cohere when `COHERE_API_KEY` is set. Otherwise the
   slots are split evenly between policy docs and decision records.
7. **Generate** (`generation.py`) — Gemini answers with a citation per claim.
   Citations to anything that wasn't retrieved are stripped, and an answer with
   none left is replaced by the retrieved sources. Identical prompts are answered
   from an in-process cache; the prompt contains the retrieved records, so users
   with different access never share an entry.
8. **Second chance** (`planner.py`) — before refusing, Gemini is asked whether one
   of the fixed queries from step 3 fits. It only fills in a form that is checked
   against allowed values; it never writes SQL. This catches numbers questions the
   wording rules miss, and costs one extra call only on would-be refusals.

## Vector storage

`RAG_VECTOR_BACKEND` picks one of:

| Value | Where vectors live | Survives a Render restart |
|---|---|---|
| `numpy` (default) | in process, mirrored to `RAG_CHROMA_DIR` | no |
| `chroma` | ChromaDB in process, stored in `RAG_CHROMA_DIR` | no |
| `chroma` + `CHROMA_HOST` | your own Chroma server | yes |

Chroma Cloud isn't an option: it was wound down in December 2026.

**Never** add `sentence-transformers` to `requirements.txt`. It makes
`langchain-text-splitters` load torch, which takes the 512MB instance down.

Peak memory in a Linux container capped at 512MB, over a full index build plus
124 questions (embedding and generation calls stubbed): **195MB** `numpy`,
**235MB** embedded `chroma`, **273MB** embedded `chroma` with LangSmith tracing.

If environments share a Chroma server, **give each its own `RAG_CHROMA_PREFIX`**.
Syncing removes vectors whose decision isn't in the local database, so two
environments sharing a prefix would delete each other's index.

Indexes sync in the background, on first use and at most every five minutes
after that, embedding only new or changed text. Questions never wait for past
decisions to be embedded; until the first sync after a restart finishes, answers
that rely on them say they may be incomplete.

## Tracing

`LANGSMITH_TRACING=true` plus `LANGSMITH_API_KEY`, and `LANGSMITH_ENDPOINT` if
the account isn't in the default US region (a 403 is the symptom). Agent and customer names,
usernames, emails, phone numbers and links are masked first (`tracing.py`), and
record answers, answers that quote the reasons people typed, and earlier answers in
the conversation are withheld entirely.
Order numbers, areas and risk details are sent as they are.

## Who sees what

| Data | Manager | Agent |
|---|---|---|
| Orders, customers, feedback, decisions | all | own area |
| Agents' location, phone, workload | all | own only |
| Agents' performance and earnings | all | own only, or by agent within their area |
| Which orders to reassign | all | none: only a manager can reassign |
| Activity log | all | own actions, and changes to orders in their area |
| Alerts | own | own |

Never readable from chat: password hashes, usernames, other people's chats and
model training metrics.

## Configuration that matters

| Variable | Default | Why |
|---|---|---|
| `RAG_EMBEDDING_PROVIDER` | `gemini` | `local` loads ~365MB of torch, too much for a 512MB instance. |
| `RAG_RERANK_ENABLED` | `false` | Local cross-encoder; pulls torch in, so dev machines only. It also showed length bias here, ranking a short policy doc last behind verbose decision records. |
| `RAG_WARM_ON_BOOT` | `true` | Only does anything with local models. Harmless (and skipped) on the API provider. |
| `RAG_MAX_INDEXED_DECISIONS` | `300` | Bounds cold-start rebuild time. `0` indexes everything. |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Generation model. Production sets `gemini-3.5-flash-lite`. |

**Switching embedding provider changes vector dimensions** (3072 vs 384). The
store detects this and rebuilds on first use, so no manual step is needed —
but that first query pays for the rebuild.

## Reindexing

```sh
cd backend
FLASK_APP="app:create_app" python3 -m flask rag-reindex
```

Use `app:create_app`, **not** `run.py` — the latter calls
`eventlet.monkey_patch()`, which buries the result under monkey-patch warnings
and teardown tracebacks that read like a crash on a deploy log.

The index also rebuilds itself lazily on first query whenever it's missing or
short, so a deploy doesn't strictly need this.

## Known limits

- **Free-tier generation is 20 requests/day per model**, shared with the chat
  assistant. Past the cap, answers stay grounded and cited but are no longer
  synthesised into prose — they're presented as a formatted list of the
  retrieved sources. This is routine, not an error path.
- **Embeddings are rate-limited per minute** (~100 texts). Reindexing paces
  itself to stay under; queries embed one text and never come close.
- **No persistent disk on Render**, so the index is rebuilt after every
  restart: roughly a minute per 100 decisions with API embeddings. It runs
  in the background, and history answers are incomplete until it finishes. A Chroma server avoids this;
  embedded ChromaDB does not.
- **The SOP corpus is six documents, ~476 words.** Anything outside those
  topics is correctly refused — coverage is limited by content, not by code.
  Customer-unreachable scenarios, for example, aren't covered anywhere.
- **`chat_service` routes the `general`, `agent_performance` and `reassign_suggestion` intents to RAG.**
  The others keep their existing structured reply.
- **In `/chat`, counts, rankings, look-ups and earnings go to RAG whatever the intent.** Weather, and what
  the AI saved ("how much did we save?"), keep their own reply. Only the wording rules in `wording.py`, `analytics.py`, `records.py` and `reasons.py`
  decide this, so a question only the planner would catch can still get another intent's reply.
- **"Today" can mean two days.** Orders are counted by the day they were created, as on the
  dashboard. Questions about what is due, overdue or still to be delivered go by the deadline, in
  Indian time. An order doesn't record when it was delivered or failed (only the activity log does), so
  "delivered today" means created today and delivered since, and "delivered on time" can't be told.
  The answers say so.
- **"Earnings" are the value of delivered orders**, as on the Earnings page; no pay or commission is saved.
  They count the agent's own deliveries, by the day the order was created, so an old order delivered
  today isn't in today's. The answer adds what the orders still open are worth.
- **"How are my agents performing this week?" starts on Monday.** If nothing has been delivered or
  failed yet in the days asked about, the answer covers the last 7 days and says so.
- **Reassignments are only suggested within an area**, because the app refuses any other. Orders without
  an active agent come first, then pending ones are moved until agents who share an area have about the
  same number. With one agent per area, as in the sample data, only orders without an agent can be moved.
- **The app has no "cancelled", "returned" or "lost" status.** Those questions get the failed and
  postponed orders, and the answer says so.
- **A condition the rules don't know is left out without a word.** "How many paid orders failed?" counts
  every failed order.
- **How weather affects success or revenue** is recognised by the wording rules in `weather.py`, in
  both chats and whatever the classifier scored. The figures average the AI's predictions over the
  last 7 or 30 days. An agent gets their own area only.
- **Why an order failed or was postponed is only known from the reason typed at the time.**
  `reasons.py` matches it by word to five kinds: weather, traffic, customer not available, refused
  or cancelled, and address. A question that names one is held to it, in both chats. "Why do orders
  fail?", or a reason of no known kind, lists every reason saved. A wording it doesn't know is left
  out of the counts, so a count of 0 also shows the reasons that were saved.
- **The weather and traffic during a delivery aren't saved**, so "which agent performs best in the
  rain?" is answered with "I can't tell". Questions about decisions use the weather when the AI
  decided. An answer that still leaves out weather or a reason the question named says so.

## Evaluation

```sh
cd backend
python3 -m tests.rag.eval.run_eval              # local embeddings, ~1 min
python3 -m tests.rag.eval.run_eval --gemini     # what production uses, ~2 min
python3 -m tests.rag.eval.run_eval --langsmith  # also record as an experiment
```

108 questions: policy, history, numbers, statuses, weather, failure reasons, records, follow-ups, typos and
unrelated ones that must be refused. It scores whether the right source was reached, not the wording
of the answer, and uses no generation quota.

## Tests

`backend/tests/rag/` is hermetic pytest: a throwaway database and index per run,
no network, no quota. Runs can go in parallel. They use the *local* embedding
model, so install `requirements-dev.txt`.

```sh
cd backend && python3 -m pytest tests/rag -q

# the same tests on ChromaDB instead of numpy
RAG_TEST_VECTOR_BACKEND=chroma python3 -m pytest tests/rag -q
```
