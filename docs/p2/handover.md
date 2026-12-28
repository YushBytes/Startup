# Handover: Person 2, AI intelligence

Status: **tested locally with a scripted model, never with a real provider.** Try it with a key before relying on it.

## What it does

`packages/ai-intelligence` is a service of its own. It answers the platform's other services and follows events.

| Part | File | What it does |
| --- | --- | --- |
| Gateway | `gateway.py`, `providers.py` | The only way to a model: Gemini, and optionally any server with OpenAI's chat format as a fallback |
| Project profile | `profile.py` | Reads manifests with parsers. The model may only add facts with a quote that really occurs |
| Copilot | `copilot.py` | Proposes page text and asks for what is missing |
| Workflow | `analysis.py`, `core_client.py` | From `analysis.requested` to suggestions and `analysis.completed` |
| Compatibility | `compatibility.py` | Rules and test results give the verdict. The model only words the explanation |
| Retrieval | `rag.py` | Published pages in pgvector, and answers that cite them |
| Evaluation | `evaluation.py`, `ranking.py` | Scores on synthetic data, and similar projects as a baseline |
| Guard | `guard.py` | Redaction, fencing of untrusted text, checks on output ([threat model](threat-model.md)) |

## How an analysis runs

1. The owner turns on `ai_allowed`. Someone on the team calls `POST /api/v1/projects/{project_id}/analysis`, at most 20 times a day.
2. The service reads the project from Person 1's API, and the text of the newest file that passed its scan from Person 3's.
3. It sends proposals and questions to Person 1's API and publishes `analysis.completed`.
4. The team accepts, corrects or rejects each proposal. Nothing changes before that.

## Internal routes

Port 8001, header `X-Service-Key` with `AI_SERVICE_KEY`. Not reachable from the internet.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/internal/ai/compatibility` | Verdict and explanation for one scanned file and one system. Needs `ai_allowed` |
| POST | `/api/v1/internal/ai/answers` | An answer from one project's published text, or `supported: false` |
| GET | `/api/v1/internal/ai/projects/{project_id}/similar` | Similar projects |

The caller checks that the person may see the project.

## Settings

`GEMINI_API_KEY` is the only one you need. Without it the service starts, analyses wait for about 9 hours, and answers
give 503. **Use a paid key for private projects**: see the [threat model](threat-model.md).
Optional: `AI_MODEL` (`gemini-3.8-flash`), `EMBEDDING_MODEL` (`gemini-embedding-2`), `AI_DAILY_BUDGET_USD` (10),
`AI_REQUESTS_PER_MINUTE`, `AI_TIMEOUT_SECONDS`, `AI_WORKER_THREADS`, `ARTIFACTS_API_URL`, the prices `AI_INPUT_PRICE`, `AI_OUTPUT_PRICE` and
`EMBEDDING_PRICE`, and the five `FALLBACK_` settings together.

Start it with `docker compose --profile app --profile ai up -d --build --wait`, or on a server with `COMPOSE_PROFILES=ai`.

## Embeddings

`gemini-embedding-2` with **768 dimensions**, in the table `rag_chunks`. For another model of that size, change `EMBEDDING_MODEL` and run
`ai-intelligence rag-rebuild`. Another size also needs a migration.
To index projects that were published before the service first ran, run `rag-rebuild` once.

## Evaluation

`ai-intelligence evaluate SUITE data/evaluation-datasets/ai-SUITE.json` asks the real model, stores the scores and exits 1 when they got worse.
The suites are `parsers` (which reads `ai-extraction.json`), `extraction`, `classification`, `compatibility`, `rag` and `injection`. Run them before you change a prompt or a model.

## For the others to review

**Person 1**
- `analysis.requested` and `POST /projects/{project_id}/analysis` are new, because no event told this service about drafts.
- There is no field for the setup guide and the checklist. The guide is discarded for now.
- `PublishedProject` does not say whether the owner allows AI, so public pages are embedded without asking.

**Person 3**
- Proposed: `GET /api/v1/internal/artifacts/{artifact_id}/extract` returns `SafeExtract` (`schemas.py`). Until it exists, analyses see only the
  project's text, and compatibility answers 404.
- Test runs are sent as `TestedOn`. Without one, no verdict is better than `likely_compatible`.

**Person 4**
- Three tables in migration `0016_ai`. Records of calls are kept for 90 days, which the service itself enforces.
- Prometheus finds the service by name, so `ServiceDown` does not fire where it is switched off, nor when it disappears.
- No table here holds a user's ID, so there is nothing to erase per person. The text of closed projects leaves the index.

## Limits

- Only public pages are indexed, not documentation of single versions. `index_project` can take it once Person 3 delivers it.
- The minimum score of a passage (0.3) is a guess until it is measured with real embeddings.
- A request that timed out may be billed, but is recorded as free.
- No model is trained, because there is no data yet that would justify it.
