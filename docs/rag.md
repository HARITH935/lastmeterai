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
   dates and decision, and resolves agent names to ids.
3. **Analytics** (`analytics.py`) — counts, rates and trends are answered by
   fixed SQL queries and a text template. No Gemini call, exact numbers.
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

## Vector storage

`RAG_VECTOR_BACKEND` picks one of:

| Value | Where vectors live | Survives a Render restart |
|---|---|---|
| `numpy` (default) | in process, mirrored to `RAG_CHROMA_DIR` | no |
| `chroma` | your Chroma server (`CHROMA_HOST`/`CHROMA_PORT`) | yes |
| `chroma_cloud` | Chroma Cloud (`CHROMA_API_KEY`/`TENANT`/`DATABASE`) | yes |

Both Chroma options use the HTTP-only client. **Never** add the full `chromadb`
package or `sentence-transformers` to `requirements.txt`: the first shares a
module name with the client, and the second makes `langchain-text-splitters`
load torch, which takes the 512MB instance down.

Peak memory in a Linux container capped at 512MB, over a full index build plus
124 questions (embedding and generation calls stubbed): **188MB** `numpy`,
**199MB** `chroma`, **241MB** `chroma` with LangSmith tracing.

**Set a different `RAG_CHROMA_PREFIX` per environment.** Syncing removes vectors
whose decision isn't in the local database, so two environments sharing a prefix
would delete each other's index.

Indexes sync on first use and at most every five minutes after that, embedding
only new or changed text.

## Tracing

`LANGSMITH_TRACING=true` plus `LANGSMITH_API_KEY`. Agent and customer names,
usernames, emails and phone numbers are masked first (`tracing.py`). Order
numbers, areas and risk details are sent as they are.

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
- **No persistent disk on Render**, so the `numpy` index is rebuilt after every
  restart: roughly a minute per 100 decisions with API embeddings, paid by
  whoever asks first. The Chroma backends avoid this.
- **The SOP corpus is six documents, ~476 words.** Anything outside those
  topics is correctly refused — coverage is limited by content, not by code.
  Customer-unreachable scenarios, for example, aren't covered anywhere.
- **`chat_service` routes only the `general` intent to RAG.** Every other
  intent keeps its existing structured reply.
- **In `/chat`, the intent classifier runs first**, so a numbers question it
  recognises as another intent never reaches the analytics step. The dashboard
  assistant always goes straight to RAG.

## Evaluation

```sh
cd backend
python3 -m tests.rag.eval.run_eval              # local embeddings, ~1 min
python3 -m tests.rag.eval.run_eval --gemini     # what production uses, ~2 min
python3 -m tests.rag.eval.run_eval --langsmith  # also record as an experiment
```

62 questions: policy, history, numbers, follow-ups, typos and unrelated ones that
must be refused. It scores whether the right source was reached, not the wording
of the answer, and uses no generation quota.

## Tests

`backend/tests/rag/` is hermetic pytest: a throwaway database and index per run,
no network, no quota. Runs can go in parallel. They use the *local* embedding
model, so install `requirements-dev.txt`.

```sh
cd backend && python3 -m pytest tests/rag -q

# the same tests against a Chroma server
chroma run --port 8000 &
RAG_TEST_VECTOR_BACKEND=chroma python3 -m pytest tests/rag -q
```
