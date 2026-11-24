# NEXUS: Technical Report

NEXUS is a self-hosted GitHub App and web UI that indexes repositories at the level of functions and classes, builds a call graph, and answers questions about the code with file-and-line citations. It also writes PR descriptions and replies to `@codeagent` mentions. This report explains how it works, why each technology was chosen, what to study to defend it, and where it falls short.

All numbers quoted below were measured on this stack during development: `psf/requests` (744 chunks, 2,112 call edges), `Yuvraj-018/NEXUS` (255 chunks) and `pallets/itsdangerous` (154 chunks).

---

## 1. Architecture Deep-Dive

Seven processes run under Docker Compose on one bridge network, `codeagent_net`:

- **FastAPI backend (8090):** receives webhooks and serves the HTTP API.
- **Celery worker:** does the slow work (indexing, PR descriptions, mention replies).
- **PostgreSQL (5432):** the system of record for repositories, jobs, PR comments and query history.
- **Redis (6379):** the Celery broker and result backend.
- **Ollama (11434):** serves the `nomic-embed-text` embedding model and the local fallback LLM.
- **ChromaDB (8000):** stores the vectors.
- **Next.js frontend (3000):** the landing page and chat UI.

Each indexed repository also gets two artifacts on the shared `/repos` volume: a shallow checkout at `/repos/{owner}/{name}/src` and a SQLite code graph at `/repos/{owner}/{name}/graph.db`.

The design rests on one rule: **anything slow happens outside the request that triggered it**. GitHub retries a webhook if it doesn't get a response within about 10 seconds, so the webhook handler only verifies, records and enqueues. Users want to watch an answer form, so the query path streams every stage over Server-Sent Events instead of blocking for the full answer.

### Flow A: a push arrives and becomes indexed state

**1. GitHub sends the event.** A developer pushes to the default branch of an installed repository. GitHub sends `POST /webhook` with `X-GitHub-Event: push` and an `X-Hub-Signature-256` header: an HMAC-SHA256 of the raw request body, keyed with the App's webhook secret.

**2. The webhook handler verifies and records.** `github_webhook` (`backend/github_app/webhooks.py`) reads the raw bytes before any JSON parsing. The HMAC has to be computed over exactly what GitHub signed, and re-serialised JSON would not match. `verify_signature` recomputes the digest and compares it with `hmac.compare_digest`, which runs in constant time so an attacker cannot recover the signature byte by byte from timing differences. A mismatch returns `401`, and the client IP plus the payload's SHA-256 are logged; the payload itself never is.

On success, `handle_push` checks two things:
- the ref is `refs/heads/{default_branch}` (pushes to feature branches don't change what NEXUS answers about), and
- the push is not a branch deletion.

It then upserts the repository row (`ON CONFLICT (github_repo_id)`, so renames and transfers update in place) and inserts an `indexing_jobs` row with status `queued` and the pushed commit SHA. Finally it publishes `index_repo_task` to Redis. The publish is a blocking network call, so it runs in `asyncio.to_thread` to keep it off the event loop. The handler returns `200` with the job ID, typically in a few milliseconds.

**3. A worker picks up the job.** The Celery worker runs with `--concurrency=2`, `worker_prefetch_multiplier=1`, `task_acks_late=True` and `task_reject_on_worker_lost=True`:
- **Late acknowledgement:** the Redis message is acknowledged only after the task finishes, so a worker killed mid-index gets the job redelivered instead of losing it.
- **Prefetch of 1:** a worker never reserves a second long job while one is still running.

The task body is `asyncio.run(run_indexing_pipeline(repo_id, job_id))`. Each task gets a fresh event loop, which is why the asyncpg pool, the ChromaDB client and the httpx clients are all created inside the task rather than at import time.

**4. The pipeline takes a lock.** `run_indexing_pipeline` (`backend/indexing/pipeline.py`):
- sets a `repo_id` context variable, so every JSON log line from this task carries the repo ID without passing it through every function;
- takes a **Postgres session-level advisory lock** keyed on `hashtext('index:' || repo_id)`. A burst of five pushes therefore produces five serialised runs rather than five writers interleaving in the same Chroma collection and SQLite file. If the worker dies, Postgres releases the lock with the session;
- marks the job `running` and the repo `indexing`.

**5. The checkout is synced.**
- **Default branch:** `_resolve_default_branch` asks GitHub for it through PyGithub, run in a thread. The wrapper refreshes the installation token once on a `401`, because tokens can expire while a job waits in the queue.
- **Fetch:** `clone_or_pull` runs `git init` (first time only), then `git fetch --depth=1 <url> <branch>`, then `git reset --hard FETCH_HEAD` and `git clean -fdx`.
- **The token stays out of `.git/config`:** the URL includes the installation token as `x-access-token:<token>@github.com/...`, but because the fetch is by URL rather than through a configured remote, the token is never written to disk.
- **Stalls and retries:** `GIT_HTTP_LOW_SPEED_LIMIT=1000` with `GIT_HTTP_LOW_SPEED_TIME=60` aborts a stalled transfer instead of hanging the worker, and failures retry three times with exponential backoff.
- **Redaction:** any error text is passed through a regex that replaces the token before it can reach a log or the `error_message` column.

**6. tree-sitter turns files into semantic chunks.** `extract_repo` runs in a thread because parsing is CPU-bound.
- **File selection:** `walk_repo` prunes `node_modules`, `.git`, `vendor`, `dist`, `build`, `__pycache__`, virtualenvs and hidden directories. It skips symlinks, files over 500 KB, and binaries (detected by a NUL byte in the first 8 KB), and maps extensions to one of five grammars: Python, JavaScript/JSX, TypeScript, TSX, Go and Java.
- **Error handling:** a file that isn't valid UTF-8 is skipped with a warning. A file with syntax errors is still indexed, because tree-sitter produces a usable tree with `ERROR` nodes around the bad region.

`extract_chunks` (`backend/indexing/chunker.py`) walks the concrete syntax tree:
- **Functions:** every top-level function becomes one chunk. This includes decorated functions, `export`-wrapped declarations and JS/TS `const handler = () => {}` bindings.
- **Classes:** a class becomes a *skeleton* chunk (its signature, fields and decorators, with each member body replaced by a pointer line such as `... login (L14-L16)`), plus one chunk per method with `parent_class` set. Nested classes recurse.
- **Go:** methods get their receiver type as `parent_class`, and `type X struct{}` declarations become class chunks.
- **Comments:** contiguous comments directly above a definition become its docstring (Python uses the body's string literal instead).
- **Oversized functions:** a function estimated at more than 1,500 tokens is split *between top-level statements of its body*, so an `if` or `try` block is never cut in half. The parts are named `name[part_k_of_n]` and share the same `symbol`.
- **Everything else:** imports, constants and top-level statements are grouped into `module_level` chunks.

Each chunk records the names it calls (from `call`, `call_expression`, `method_invocation` and similar nodes), whether each call was made through a receiver (`obj.name()`) or bare (`name()`), and the file's imports. Its ID is `sha256(repo, path, node_type, parent_class, name)`, with a `#n` suffix to keep Java overloads distinct. On `psf/requests` this produces 489 methods, 146 functions, 72 classes and 37 module-level chunks in about 0.2 s.

**7. Only changed chunks are embedded.**
- **What changed:** `VectorStore.existing_hashes` pages through the collection's metadata. Each new chunk's embedding input (a header with language, path, type, name and class, then the docstring and code) is hashed, and only chunks whose hash differs are sent to Ollama.
- **Measured effect:** a one-line change to `core/llm.py` re-embedded **1 of 255** NEXUS chunks.
- **Request shape:** embedding uses `POST /api/embed` with the `search_document: ` prefix that nomic-embed-text was trained with, in batches of 16 run concurrently with `asyncio.gather`. Input is capped at 6,000 characters because the model's hard context is 2,048 tokens. If Ollama still reports a context-length error, the input shrinks by 25% and retries. Other 4xx errors fail immediately; 5xx and transport errors back off exponentially.
- **Storage:** vectors are upserted in batches of 500 into the collection `repo_{sanitised_full_name}`, which uses cosine distance on Chroma's HNSW index. Metadata includes `symbol`, `file_path`, line range, `parent_class` and `content_hash`. IDs present in the collection but absent from the new extraction (deleted files, renamed functions) are deleted.

**8. The code graph is rebuilt and resolved.** `build_graph` opens `graph.db` in WAL mode and, in a single transaction, replaces all rows of `symbols`, `call_edges` (with an `is_member` flag) and `import_edges`. Readers see either the old graph or the new one, never a mix.

`resolve_call_edges` then makes a second pass that maps each bare callee name to a concrete symbol. Name resolution is ambiguous, so each candidate set is narrowed in order:
1. **Call style:** `obj.name()` prefers methods and `name()` prefers free functions, falling back to all candidates when the preferred kind doesn't exist (Java's implicit `this`).
2. **Same file:** if one definition in the caller's own file matches, it wins.
3. **Imports:** next comes a definition in a file the caller imports from, matched by path segment, so module `os` matches `os.py` but not `pos/util.py`.
4. **Unique definition:** a single definition anywhere in the repo.
5. **Otherwise, unresolved:** no edge is guessed.

On `psf/requests`, 947 of 2,112 edges resolve. The rest are mostly calls into the standard library and third-party packages, which aren't in the graph.

**9. Completion.** The job becomes `complete` with the commit SHA, the repo becomes `complete` with `indexed_at` and `chunk_count`, and the advisory lock is released. If any step raises a domain error (`CloneError`, `EmbeddingError`, `VectorStoreError` and so on) or an unexpected exception, the job is marked `failed` with the error text and the exception propagates, so Celery records it too.

**State at the end of Flow A:**

| Store | Contents |
|---|---|
| PostgreSQL | `repos` row with status `complete`, `chunk_count` and `indexed_at`; `indexing_jobs` row with status `complete`, `commit_sha`, start and end times |
| ChromaDB | one 768-d vector per chunk, with code as the document and location, symbol and hash as metadata |
| SQLite `graph.db` | `symbols`, resolved `call_edges` and `import_edges` for the current commit |
| `/repos/.../src` | a shallow checkout at that commit, which the citation viewer reads |

### Flow B: "What happens when a user resets their password?"

**1. The question enters.** The web UI sends `POST /api/query/stream` with `{repo_full_name, query}`. Before any stream opens, `_queryable_repo` looks up the repository, so an unknown repo is a plain `404` and a never-indexed one a `409 Repository not indexed yet`. These are ordinary HTTP errors the UI can show, not events buried in a stream.

The same agent also serves:
- `POST /api/query`, a single JSON response;
- `@codeagent` comments, where the `issue_comment` webhook queues `respond_to_mention` on Celery and the bot posts the answer as a GitHub comment.

**2. LangGraph initialises state.** `stream_query` confirms the Chroma collection exists, then calls `.astream()` on the compiled graph (built once and cached with `lru_cache`) using `stream_mode=["updates", "custom"]`:
- the `updates` mode emits each node's state delta as it finishes;
- the `custom` mode carries answer tokens that the synthesizer writes through LangGraph's stream writer.

The initial `AgentState` holds the query, the repo, empty retrieval lists, `iteration=0` and `max_iterations=3`. `retrieved_chunks` and `traversed_chunks` use an `operator.add` reducer, so each round's results append instead of replacing. The ChromaDB client is passed in `config["configurable"]` rather than stored in state, because state should be data and serialisable.

**3. The intent router classifies the question.** The router sends the question to the small model (`openai/gpt-oss-20b` on Groq) in JSON mode, with few-shot examples of all three intents:
- `direct_lookup`: a question about one named symbol;
- `multi_hop`: a flow that must be followed across functions;
- `architectural`: a survey of how a concern is structured.

"What happens when a user resets their password?" is a flow, so it returns `multi_hop` with planned searches such as `password reset request handler`, `generate password reset token`, `send reset email` and `update user password hash`. The original question is kept as the first search query.

Guardrails apply: an unknown intent becomes `multi_hop`, and a `direct_lookup` with no symbol is demoted to `multi_hop`. The UI receives `status: {stage: "intent", intent: "multi_hop", queries: [...]}`.

**4. Retrieval.** `retrieval_node` embeds every search query in one batch with the `search_query: ` prefix (it must match the training-time pairing with `search_document: `). It runs a top-8 Chroma query for each, always filtered by `repo_full_name`.
- **Test files:** chunks from test paths (`tests/`, `test_*.py`, `*.spec.ts`, `conftest.py` and so on) get a +0.08 distance penalty unless the question mentions tests. Tests mirror the code they exercise and otherwise crowd out the implementation; on `psf/requests`, six of the top twelve hits were tests before this change.
- **Merging:** results are merged by keeping each chunk's best distance, capped at the 12 best, and filtered against everything already gathered.
- **Direct lookups:** a `direct_lookup` skips embedding on its first round and fetches by the `symbol` metadata field instead, which is exact rather than approximate.

The node returns the new chunks plus `frontier_ids`, the IDs this round added.

**5. Graph traversal**, which runs only for `multi_hop`. A conditional edge after retrieval routes `multi_hop` questions to `graph_traversal` and everything else straight to reflection. Traversal is what turns similarity search into actual code-path following.
- **One hop out:** `GraphDB.neighbours(frontier)` returns every one-hop edge in both directions: what the frontier calls, and who calls it.
- **Ranking:** each neighbour is scored by the distance of the chunk that led to it, plus 0.05 for a callee or 0.10 for a caller. So the function the best hit calls outranks a weak semantic match, and callees (what the code does) outrank callers (how it's reached).
- **Fetching:** the top 20 unseen neighbours are fetched from Chroma by ID and tagged with their relation.

For the password question, this is where the token generator, the mail sender and the hash update join the context, even if none of them shared words with the question.

**6. Reflection and the loop.** `reflection_node` stops immediately in two cases: the iteration budget is spent, or the previous follow-up round found fewer than three new chunks (another round would only repeat itself).

Otherwise it asks the small model whether anything essential is missing. The prompt contains:
- an index of everything gathered (one line per chunk: location, type and name, up to 30 lines), which stops the model from reporting gaps that are already present;
- the full code of the most relevant chunks, within a 4,000-character budget.

If the model reports gaps, the node increments `iteration`, replaces `search_queries` with targeted follow-ups (for example `password reset token expiry check`) and routes back to retrieval. The loop `retrieval → traversal → reflection → retrieval` is the reason this is a LangGraph graph and not a linear chain.

**7. Synthesis.**
- **Context:** `synthesizer_node` merges retrieved and traversed chunks into one relevance order and formats them within 16,000 characters. Each block is headed `### [path:start-end] type name (class X) — callee of retrieved code`.
- **Generation:** it streams the answer from the large model (`openai/gpt-oss-120b`) with a prompt that requires prose, a `[file_path:start-end]` citation after every claim, verbatim code only, and a closing `## Code Locations` section. Every delta goes to the stream writer and becomes an SSE `token` event.
- **Clean-up:** the finished text is normalised, because gpt-oss emits zero-width spaces, non-breaking hyphens and `【lenticular】` brackets, all of which broke citation parsing.
- **Citation check:** each citation is matched to the shown chunk with the best line-range overlap (intersection over union). A citation of a whole class therefore maps to the class rather than its first method, and a citation of a path the model was never shown is dropped. Invented references don't survive.

**8. What the client receives.** Over one HTTP response:
- one `status` event per node;
- around 600–700 `token` events;
- a final `done` event: `{final_answer, citations: [{file_path, start_line, end_line, name, snippet}], intent, iterations, chunks_considered, latency_ms}`.

The query and its sources are written to `query_history`. The UI shows the stages as a live trail, streams the markdown, and renders each citation as a chip that opens the file at those lines (served by `GET /api/repos/{id}/file` from the indexed checkout, with path traversal and `.git` access rejected). Measured latency is 6.6–9.4 s per question when Groq's per-minute token budget isn't exhausted.

**LLM fallback, on every call:** the preferred Groq model is tried with up to three attempts and capped exponential backoff (honouring `retry-after`), then the other Groq model once, then the local `qwen2.5:7b` through Ollama. Streaming falls back only *before* the first token. Once text has reached the user, a broken stream is reported rather than silently restarted with different wording.

---

## 2. Every Technology Used: What It Is and Why

Each entry gives what the technology is, why it beat the obvious alternative, what it does here, and a likely interview question with the answer.

### tree-sitter (py-tree-sitter 0.25.2, five grammars)
- **What it is:** a parser generator and library that turns source code into a full concrete syntax tree, fast enough to run on every keystroke in an editor.
- **Why not regex or character splitting:** regex can't parse nested structures, and is fooled by strings or comments that look like code and by multiline constructs. A character splitter such as LangChain's `RecursiveCharacterTextSplitter` cuts wherever the budget runs out, so a function's signature lands in one chunk and its body in another. Neither knows where a function ends. tree-sitter knows exactly, for every supported language, with one API.
- **What it does here:** chunks code at function, class and method boundaries; builds class skeletons; extracts docstrings, imports and call sites; splits oversized functions between body statements; and diffs PR files symbol by symbol.
- **Interview Q:** *"What happens when the file has a syntax error?"*
  - **A:** tree-sitter is error-tolerant. Its GLR-based parser recovers by inserting `ERROR` or `MISSING` nodes around the broken region and keeps parsing the rest, so the healthy functions in a half-edited file still produce correct chunks. We log `has_error` and index the tolerant parse.
  - **Follow-up:** version 0.26.0 crashed natively on `requests/docs/conf.py`, so the pin is 0.25.2. Native extensions need crash testing on real repositories, not just unit tests.

### ChromaDB (server 1.5.9, `chromadb-client`)
- **What it is:** an open-source vector database. You store embeddings with metadata and ask for the nearest neighbours of a query vector.
- **Why not Pinecone, Qdrant or pgvector:**
  - *Pinecone* is a hosted service, which breaks the self-hosted, no-external-dependency requirement.
  - *Qdrant* is excellent but adds tuning surface this scale doesn't need.
  - *pgvector* would consolidate storage into Postgres, which is a fair choice. But it couples vector load to the transactional database, and Chroma's per-collection isolation maps naturally onto one-collection-per-repository.
  - Chroma runs as one container, has a Python-native async client and supports metadata filtering.
- **What it does here:** stores one 768-d vector per chunk with its code and location metadata; answers top-k similarity queries filtered by `repo_full_name`; serves exact metadata lookups by `symbol` and fetches by ID for graph traversal.
- **Interview Q:** *"Is the search exact? What index is it?"*
  - **A:** No, it's approximate. Chroma uses HNSW, a layered proximity graph searched greedily from a coarse top layer down, roughly logarithmic in collection size. Recall depends on build and search parameters (`M`, `ef`). We use cosine distance because nomic embeddings are normalised.
  - **Second safeguard:** isolation between repositories is enforced twice, by a separate collection per repo *and* a `where` filter on every query. Defence in depth costs nothing here.

### LangGraph (1.2)
- **What it is:** a library for building LLM workflows as a state machine (nodes, edges, conditional edges, cycles) over a typed shared state.
- **Why not a LangChain chain:** a chain is a pipeline that runs once from start to end. This agent needs a **cycle** (reflection sends it back to retrieval), **conditional routing** (graph traversal only for multi-hop), **accumulating state** (each round appends to the evidence through `operator.add` reducers) and **per-node streaming**. In LangGraph each of those is a primitive. In a chain they'd be hand-written control flow.
- **What it does here:** runs `intent_router → retrieval → [graph_traversal] → reflection ⟲ → synthesizer`, streams node updates and synthesizer tokens (`stream_mode=["updates","custom"]`), and caps runaway loops with `recursion_limit=50` plus our own `max_iterations=3`.
- **Interview Q:** *"How do you stop an agent loop from running forever, and how is state merged across iterations?"*
  - **A:** termination is explicit in the reflection node: it stops on the iteration budget, and also when a follow-up round brings fewer than three new chunks, so it detects convergence. LangGraph's recursion limit is a second safety net.
  - **State merging:** state keys either overwrite (`search_queries`, `iteration`) or use a reducer. `retrieved_chunks: Annotated[list[dict], operator.add]` appends each node's return value, which is why nodes return only the *new* chunks.

### Celery with Redis
- **What it is:** Celery is a distributed task queue; Redis is the message broker between the API and the workers.
- **Why not FastAPI `BackgroundTasks`:** background tasks run inside the API process after the response is sent. A large index takes minutes; if the API restarts or deploys mid-index, the work is lost with no record, and CPU-heavy parsing competes with request handling on the same machine. Celery gives:
  - a durable queue;
  - separate worker processes that scale independently;
  - retries with backoff (`autoretry_for=(GitHubAPIError,…)`);
  - late acknowledgement, so a crashed worker's job is redelivered.
- **What it does here:** runs `index_repo`, `generate_pr_description`, `respond_to_mention` and `purge_repo` tasks, and on worker start, `cleanup_stale_jobs` fails jobs stuck in `running` for more than 30 minutes.
- **Interview Q:** *"A worker is OOM-killed mid-index. What happens?"*
  - **A:** with `acks_late` and `reject_on_worker_lost`, the message was never acknowledged, so Redis redelivers it after the transport's `visibility_timeout`. That's an hour by default, which we observed when a worker restart interrupted two jobs.
  - **The database row:** meanwhile the job is still `running`, which is why the stale-job cleanup exists.
  - **Re-running is safe** because the pipeline is idempotent: vectors are upserted by deterministic chunk ID, the graph is replaced atomically, and the advisory lock prevents concurrent runs on the same repo.

### GitHub App (RS256 JWT plus installation tokens)
- **What it is:** an integration that acts as itself (a bot identity) on the repositories where it's installed, with fine-grained permissions chosen by the installer.
- **Why not an OAuth App or a personal token:** an OAuth App acts *as a user*, with that user's access to everything. A personal token is tied to one human and breaks when they leave. A GitHub App:
  - gets per-installation, least-privilege access (contents read; issues and pull requests write);
  - posts as `codebase-intelligence-agent[bot]`;
  - receives webhooks for every installation through one endpoint;
  - uses tokens that expire after an hour.
- **What it does here:** `generate_jwt` signs a JWT (`iss` = App ID, `iat` backdated 60 s, `exp` at +9 min, under GitHub's 10-minute limit) with the App's private key. `get_installation_token` exchanges it for an installation token, cached until five minutes before expiry and refreshed once on `401`. Webhooks register repositories on install, re-index on push, purge data on removal, describe PRs and answer mentions.
- **Interview Q:** *"Walk me through App authentication. Why two kinds of token?"*
  - **A:** the JWT proves you are the App, and it can only call App-level endpoints such as listing installations or creating tokens. To act on a repository you exchange it for an installation token, scoped to that installation's repositories and permissions. This separation is what lets an organisation install the App on three repos without exposing the other three hundred.
  - **Edge case:** the JWT's `iat` is backdated because GitHub rejects tokens issued "in the future" when clocks drift.

### SQLite for the code graph (aiosqlite)
- **What it is:** an embedded relational database stored in a single file, here one `graph.db` per repository.
- **Why not Neo4j or NetworkX:**
  - The queries are one-hop lookups ("who calls X", "what does X call"), which are indexed `SELECT`s on an edge table, sub-millisecond at these sizes.
  - Neo4j adds a JVM service, a query language and operational weight for traversals we don't run.
  - NetworkX holds the whole graph in memory and isn't persistent, so every API process and worker would have to rebuild or load it.
  - SQLite gives durable, transactional, zero-setup storage per repo, and deleting a repository is deleting a file.
- **What it does here:**
  - **Tables:** `symbols`, `call_edges(caller_id, callee_name, callee_id, is_member)` and `import_edges`.
  - **Writes:** an atomic replace-all on each index run.
  - **Reads:** one-hop neighbour queries for traversal, and "who calls this symbol" for PR impact analysis. Unresolved name matches are labelled as possible callers.
- **Interview Q:** *"When would you outgrow this?"*
  - **A:** when queries need variable-length paths (all transitive callers to depth N), graphs spanning repositories, or many concurrent writers. SQLite can do multi-hop with recursive CTEs (`WITH RECURSIVE`), but a graph database or a dedicated service wins once traversal depth and graph size grow together. One writer per repo, serialised by the advisory lock, suits SQLite's single-writer model.

### nomic-embed-text through Ollama
- **What it is:** an open-weights text embedding model (768 dimensions), served locally by Ollama over HTTP.
- **Why not OpenAI embeddings:** it's free, needs no API key, and keeps code on your own machines, which matters for private repositories. It has a published, reproducible training recipe and benchmarks competitively for its size.
- **What it does here:** embeds chunks with the `search_document:` prefix and queries with `search_query:`; an input cap and adaptive shrinking handle its 2,048-token context.
- **Interview Q:** *"Why prefix the text with `search_query:` and `search_document:`?"*
  - **A:** nomic-embed-text is trained contrastively with task prefixes, so queries and documents land in compatible regions of the vector space. Leaving them out, or using the same prefix on both sides, measurably hurts retrieval.
  - **Why the header:** the embedded text also begins with the chunk's language, path, type and name. That gives the model context code alone lacks: a function named `reset` in `auth/password.py` means something different from one in `cache.py`.

### PostgreSQL 16 with asyncpg
- **What it is:** PostgreSQL holds relational state; asyncpg is a fast PostgreSQL driver built for asyncio.
- **Why not synchronous SQLAlchemy:** a synchronous driver blocks the event loop on every query, stalling all concurrent webhooks and requests. asyncpg speaks Postgres's binary protocol natively, is among the fastest Python drivers, and keeps the SQL explicit. Postgres rather than SQLite for this metadata because concurrent webhook deliveries write at the same time, and we rely on row-level locking, `ON CONFLICT` upserts and advisory locks.
- **What it does here:** the `repos`, `indexing_jobs`, `pr_comments` (one row per PR, unique on `repo_id, pr_number`) and `query_history` tables; an advisory lock to serialise indexing per repo; and a transaction-scoped advisory lock per PR so two concurrent deliveries never double-post a description.
- **Interview Q:** *"Two webhook deliveries for the same PR arrive together. How do you avoid two comments?"*
  - **A:** both generate a description, then each enters a transaction that takes `pg_advisory_xact_lock(hashtext('pr:' || repo || ':' || number))`. The second waits; when it proceeds it sees the first one's `pr_comments` row and *edits* that comment instead of creating another. The lock is released automatically at commit.
  - **Why advisory locks:** they lock an application-defined key, which is exactly "this PR", without needing a row to exist first.

### PyGithub
- **What it is:** a typed Python client for GitHub's REST API.
- **Why not raw REST calls:** pagination (`pr.get_files()` walks every page), typed objects, authentication helpers and built-in retry handling, without hand-writing dozens of endpoint calls.
- **What it does here:** default-branch lookup, PR metadata and files, merge-base comparison, file contents at both commits, posting and editing comments, and review-comment replies. It's configured with a 20 s timeout and 3 retries.
- **Interview Q:** *"PyGithub is synchronous. How do you use it from async code?"*
  - **A:** every call runs through `GitHubClient.run`, which executes it in `asyncio.to_thread`. That's a worker thread, so the event loop stays free.
  - **Token expiry:** the wrapper catches `BadCredentialsException`, refreshes the installation token and retries once.
  - **A lesson learned:** explicit timeouts matter. Before they were added, a stalled connection hung an indexing job for about 12 minutes.

### FastAPI
- **What it is:** an async Python web framework with typed request models (Pydantic) and automatic OpenAPI docs.
- **Why:** native async for an I/O-bound service, Pydantic validation at the edge, `StreamingResponse` for SSE, and a lifespan hook to create and close the database pool.
- **What it does here:** the webhook receiver; the repository, query, stream, file and health endpoints; and a domain-exception handler that maps errors to HTTP status (404 / 409 / 502 / 503).
- **Interview Q:** *"What's the difference between `def` and `async def` endpoints?"*
  - **A:** FastAPI runs `def` endpoints in a threadpool and `async def` on the event loop. An `async def` that does blocking I/O freezes every request, which is why blocking calls (Celery publish, PyGithub, GitPython, file reads) are wrapped in `asyncio.to_thread` here.

### Groq, running openai/gpt-oss-120b and gpt-oss-20b
- **What it is:** a hosted inference API on custom hardware, serving open-weights models at very high token throughput.
- **Why not a 7B local model only:** small local models struggle to reason over several code excerpts and follow citation rules; Groq's free tier gives a large model at interactive speed.
  - **Model choice:** Groq retired the original `llama-3.3-70b-versatile` and `llama-3.1-8b-instant` during development, so the stack moved to `gpt-oss-120b` for synthesis and `gpt-oss-20b` for routing and reflection.
  - **Why two models:** each Groq model has its own rate-limit bucket, so splitting cheap and expensive steps doubles throughput.
- **What it does here:** intent classification and reflection (JSON mode, small model), streamed synthesis and PR descriptions (large model), with fallback down to a local model.
- **Interview Q:** *"The provider allows 8,000 tokens per minute per model. How did you design around it?"*
  - **A:** prompts are budgeted in characters (16 KB of context for synthesis, 4 KB for reflection); reflection stops early on convergence; `reasoning_effort` is set to low; and cheap steps go to the other model's bucket.
  - **Measured effect:** five back-to-back queries still queue behind the limit (37–52 s each), while spaced queries take 6.6–8.5 s. That's a throughput ceiling of the free tier, not a latency problem in the system.

### Ollama
- **What it is:** a local model server that downloads, runs and serves open-weights models over HTTP.
- **Why:** one container serves both the embedding model and the fallback LLM; its healthcheck (`ollama show nomic-embed-text`) gates the backend so indexing never races the model download; and GPU passthrough is an optional compose override.
- **What it does here:** serves `/api/embed` for every chunk and query, and `/api/chat` with `qwen2.5:7b` when Groq is unavailable.
- **Interview Q:** *"Why did embeddings fail on large chunks even with `truncate: true` and `num_ctx: 8192`?"*
  - **A:** the model's metadata fixes its context at 2,048 tokens, and that is a hard limit regardless of the request's `num_ctx`. We cap the input client-side and shrink adaptively on Ollama's context-length error. The stored chunk keeps its full code, so citations stay exact; only the embedded text is truncated.

### GitPython
- **What it is:** a Python wrapper around the `git` command-line tool.
- **Why:** the full git feature set (shallow fetch, hard reset, clean) with Python error handling. A pure-Python git implementation would be slower and less complete.
- **What it does here:**
  - `git init` (first time), `git fetch --depth=1 <url> <branch>`, `reset --hard FETCH_HEAD` and `clean -fdx`;
  - fetching by URL, so the token is never stored;
  - stall detection through environment variables, `kill_after_timeout`, and redaction of the token from errors.
- **Interview Q:** *"Why a shallow fetch?"*
  - **A:** indexing needs only the tip of the default branch. `--depth=1` downloads one commit's tree instead of the full history, often an order of magnitude less data.
  - **Trade-off:** there's no history, so features such as blame or "when did this change" would need a deeper fetch.

### Docker Compose
- **What it is:** a tool that defines and runs a group of containers, with their networks, volumes and start-up order, from one YAML file.
- **Why:** one command brings up seven services with healthchecks and dependency gating:
  - the backend waits for Postgres and Redis to be healthy, and for Ollama to have pulled its model;
  - named volumes persist data across restarts;
  - a YAML anchor shares one configuration between the API and the worker.
- **What it does here:** runs the whole stack; `docker-compose.gpu.yml` adds an NVIDIA device reservation for Ollama, which Compose can't make conditional, hence an override file.
- **Interview Q:** *"What's the difference between `depends_on` with `service_started` and with `service_healthy`?"*
  - **A:** `service_started` waits only for the container process to start. `service_healthy` waits for its healthcheck to pass. Postgres accepting connections and Ollama having the model pulled are health conditions, not start events.

### httpx, Pydantic Settings and python-jose
- **httpx:**
  - *What:* an async HTTP client.
  - *Why:* clean async streaming (`client.stream`), needed for Groq's SSE responses and for Ollama calls.
- **Pydantic Settings:**
  - *What:* typed configuration read from `.env`.
  - *Why:* one `Settings` class with defaults and types, so no configuration strings are scattered through the code.
- **python-jose:**
  - *What:* a JWT library.
  - *Why:* RS256 signing for the App JWT.
- **Interview Q:** *"Why read configuration through one cached `Settings` object?"*
  - **A:** values are validated once at start-up, so a missing or mistyped variable fails loudly then rather than deep inside a request. Tests can also override settings in one place.

### Server-Sent Events
- **What it is:** a standard for a server to push a stream of text events over one ordinary HTTP response.
- **Why not WebSockets:** the data flows one way (server to client), and SSE is plain HTTP: it works through proxies, needs no handshake, and suits request-scoped streams.
- **What it does here:** `POST /api/query/stream` emits `status`, `token`, `done` and `error` events. The browser reads the stream with `fetch` and a stream reader, because the built-in `EventSource` can't send a POST body.
- **Interview Q:** *"Why validate the repository before opening the stream?"*
  - **A:** once a `200` and the first bytes are sent, you can no longer return a `404` or `409`. Errors known up front stay proper HTTP errors; only failures *during* generation become `error` events.

### Next.js 14, Tailwind CSS v4, shadcn/ui, GSAP and Shiki
- **What they are:**
  - *Next.js 14 (App Router):* a React framework.
  - *Tailwind:* utility-first CSS.
  - *shadcn/ui:* copy-in component source built on Radix primitives.
  - *GSAP:* an animation library, including ScrollTrigger, ScrollSmoother, MotionPath and DrawSVG.
  - *Shiki:* a syntax highlighter that uses VS Code's TextMate grammars.
- **Why:**
  - Server components prerender the landing page and highlight the install guide's code at build time.
  - Tailwind and shadcn give a disciplined, accessible component base without a heavy theme layer.
  - GSAP's ScrollTrigger is the industry standard for scroll-scrubbed timelines and pinning.
  - Shiki's `github-dark-default` theme matches GitHub's own code rendering.
- **What they do here:**
  - the landing page, whose architecture diagram is one data-driven SVG rendered in two layouts and scrubbed against scroll;
  - the `/app` workspace with live agent stages, streaming markdown and a citation viewer.
- **Interview Q:** *"Why did Shiki break the page, and how did you fix it?"*
  - **A:** Shiki's default bundle loads its regex engine (Oniguruma compiled to WebAssembly) through top-level await. In Next 14's webpack setup, that made the importing client module evaluate to `undefined` during server rendering, so React crashed with "Element type is invalid".
  - **The fix:** Shiki's fine-grained core with the pure-JavaScript regex engine and explicitly imported grammars. That's smaller and needs no WebAssembly.

---

## 3. What to Study: Learning Path

Every link was checked as working when this report was written.

### AST parsing and tree-sitter
- **Learn:** concrete versus abstract syntax trees; how incremental, error-tolerant parsing works; navigating with fields such as `child_by_field_name("body")`; why grammars differ in node names across languages.
- **Unlocks:** *"Why is AST chunking better than text splitting, and how does your chunker handle classes, decorators and huge functions?"*
- **Resources:**
  - Max Brunsfeld, *Tree-sitter: a new parsing system for programming tools* (Strange Loop 2018): <https://www.youtube.com/watch?v=Jes3bD6P0To>
  - Tree-sitter documentation, "Using Parsers": <https://tree-sitter.github.io/tree-sitter/using-parsers/>
  - py-tree-sitter README and examples: <https://github.com/tree-sitter/py-tree-sitter>
  - Robert Nystrom, *Crafting Interpreters*, chapter 5 "Representing Code" (and chapter 6 "Parsing Expressions"): <https://craftinginterpreters.com/representing-code.html>
  - Gu et al., *cAST: Enhancing Code RAG with Structural Chunking via AST* (2025): <https://arxiv.org/abs/2506.15655>. This is research evidence for the exact design choice NEXUS makes.

### Vector databases and embedding quality
- **Learn:** approximate nearest-neighbour search; HNSW and its `M`/`ef` parameters; cosine versus dot product versus L2; why normalised vectors matter; task-prefixed embedding models; metadata filtering before versus after the vector search.
- **Unlocks:** *"Is vector search exact? How would you scale to 10M chunks? Why that embedding model?"*
- **Resources:**
  - Malkov and Yashunin, *Efficient and robust approximate nearest neighbor search using HNSW graphs*: <https://arxiv.org/abs/1603.09320>
  - Pinecone, "Hierarchical Navigable Small Worlds" (illustrated walkthrough): <https://www.pinecone.io/learn/series/faiss/hnsw/>
  - Nussbaum et al., *Nomic Embed: Training a Reproducible Long Context Text Embedder*: <https://arxiv.org/abs/2402.01613>
  - MTEB leaderboard, for comparing embedding models honestly: <https://huggingface.co/spaces/mteb/leaderboard>
  - ChromaDB documentation: <https://docs.trychroma.com/>

### LangGraph, stateful agents and cycles
- **Learn:** state graphs, reducers, conditional edges, cycles and termination, streaming modes, passing dependencies through `configurable`; and the research behind self-reflective retrieval.
- **Unlocks:** *"Why LangGraph over a chain? How does your agent decide it has enough context? How do you stream tokens from inside a node?"*
- **Resources:**
  - LangGraph concepts, "Low-level" (state, reducers, edges): <https://langchain-ai.github.io/langgraph/concepts/low_level/>
  - LangGraph streaming how-to (`updates`, `custom`, stream writer): <https://langchain-ai.github.io/langgraph/how-tos/streaming/>
  - LangChain Academy, *Introduction to LangGraph* (free course): <https://academy.langchain.com/courses/intro-to-langgraph>
  - Shinn et al., *Reflexion: Language Agents with Verbal Reinforcement Learning*: <https://arxiv.org/abs/2303.11366>
  - Asai et al., *Self-RAG*: <https://arxiv.org/abs/2310.11511>; and Yan et al., *Corrective RAG*: <https://arxiv.org/abs/2401.15884>. These are the retrieve-critique-retrieve pattern the reflection node implements.

### GitHub App authentication (JWT and installation tokens) and webhooks
- **Learn:** JWT structure and RS256 signing; the App-versus-installation token model; webhook signature validation; delivery retries and idempotency.
- **Unlocks:** *"How does your App authenticate? How do you know a webhook really came from GitHub? What if the same event arrives twice?"*
- **Resources:**
  - GitHub Docs, "Generating a JSON Web Token (JWT) for a GitHub App": <https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app>
  - GitHub Docs, "Generating an installation access token": <https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app>
  - GitHub Docs, "Validating webhook deliveries": <https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries>
  - GitHub Docs, "Best practices for using webhooks" (respond fast, process asynchronously): <https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks>
  - RFC 7519, JSON Web Token: <https://datatracker.ietf.org/doc/html/rfc7519>

### Async Python: the event loop, gather, BackgroundTasks versus Celery
- **Learn:** what blocks the event loop; `asyncio.gather` versus sequential awaits; `asyncio.to_thread`; why event-loop-bound objects (locks, pools) can't cross `asyncio.run` boundaries; task-queue delivery semantics (late acknowledgement, visibility timeout).
- **Unlocks:** *"Why Celery instead of BackgroundTasks? What happens when a worker dies? Why is the token lock keyed per event loop?"*
- **Resources:**
  - Python docs, "Coroutines and Tasks": <https://docs.python.org/3/library/asyncio-task.html>
  - FastAPI, "Concurrency and async / await": <https://fastapi.tiangolo.com/async/>; and "Background Tasks" (including its own caveat that heavy work belongs in a queue like Celery): <https://fastapi.tiangolo.com/tutorial/background-tasks/>
  - Celery user guide, "Tasks" (`acks_late`, retries, idempotency): <https://docs.celeryq.dev/en/stable/userguide/tasks.html>
  - Celery, "Using Redis" (visibility timeout caveats): <https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html>
  - Luciano Ramalho, *Fluent Python* (2nd ed., O'Reilly 2022), chapter 21 "Asynchronous Programming"

### Graph storage in relational databases and concurrency control
- **Learn:** adjacency-list graphs in SQL; indexing edges both ways; recursive CTEs for multi-hop queries; Postgres advisory locks (session versus transaction scope); SQLite's WAL mode and single-writer model.
- **Unlocks:** *"Why SQLite and not Neo4j? How do you prevent concurrent indexing of the same repo? How do you avoid double-posting?"*
- **Resources:**
  - SQLite, "The WITH clause" (recursive CTEs): <https://www.sqlite.org/lang_with.html>
  - PostgreSQL 16 docs, "Explicit Locking" (section 13.3.5, Advisory Locks): <https://www.postgresql.org/docs/16/explicit-locking.html>
  - Martin Kleppmann, *Designing Data-Intensive Applications* (O'Reilly 2017), chapter 2 "Data Models and Query Languages" (graph-like data models)
  - asyncpg documentation and benchmarks: <https://magicstack.github.io/asyncpg/current/> and <https://github.com/MagicStack/asyncpg>

### RAG pipeline quality: chunking, embeddings, precision versus recall
- **Learn:** how chunk boundaries affect retrieval; contextual headers on chunks; the "lost in the middle" effect and why ranking within the context budget matters; measuring retrieval (recall@k, MRR) separately from answer faithfulness; hybrid lexical and semantic search.
- **Unlocks:** *"How do you know retrieval is good? Why did your answers say 'not shown' when the code had been retrieved?"* The answer: neighbours ranked below the context budget. That's why traversed chunks inherit their origin's score.
- **Resources:**
  - Liu et al., *Lost in the Middle: How Language Models Use Long Contexts*: <https://arxiv.org/abs/2307.03172>
  - Anthropic, "Introducing Contextual Retrieval": <https://www.anthropic.com/news/contextual-retrieval>
  - Pinecone, "Chunking Strategies for LLM Applications": <https://www.pinecone.io/learn/chunking-strategies/>
  - Sourcegraph, "How Cody understands your codebase" (a production code-RAG design): <https://sourcegraph.com/blog/how-cody-understands-your-codebase>
  - Ragas documentation, for evaluating faithfulness and context precision and recall: <https://docs.ragas.io/>

### Supporting references
- Groq rate limits: <https://console.groq.com/docs/rate-limits>
- Ollama API reference: <https://github.com/ollama/ollama/blob/main/docs/api.md>
- PyGithub documentation: <https://pygithub.readthedocs.io/en/stable/>
- MDN, "Using server-sent events": <https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events>
- GSAP ScrollTrigger: <https://gsap.com/docs/v3/Plugins/ScrollTrigger/>

---

## 4. Architecture Diagram

Every service runs on the Docker bridge network `codeagent_net`; the ports are the host-mapped ones. Solid arrows are data or control flow, and dotted arrows are LLM calls.

```mermaid
flowchart TD
    %% External actors
    GH["GitHub webhooks<br/>push · pull_request · issue_comment<br/>installation events"]
    USER["Browser<br/>landing page + /app chat"]
    GROQ_API["Groq API<br/>gpt-oss-120b · gpt-oss-20b"]
    GH_API["GitHub REST API + git<br/>installation token"]
    SSE_OUT["SSE response to browser<br/>status · token · done"]

    FE["frontend :3000<br/>Next.js 14 · GSAP · Shiki"]

    subgraph API["backend :8090 · FastAPI"]
        WH["POST /webhook<br/>HMAC-SHA256 verify · 401 if invalid"]
        ROUTE{"event type?"}
        QAPI["POST /api/query<br/>POST /api/query/stream (SSE)"]
        FILE["GET /api/repos/{id}/file"]
        OPS["POST /api/repos/index<br/>GET /api/repos · status · health"]
        QAPI ~~~ FILE ~~~ OPS
    end

    REDIS[("redis :6379<br/>Celery broker + results")]

    subgraph WORKER["celery_worker · prefork ×2 · acks_late"]
        T_IDX["index_repo"]
        T_PR["generate_pr_description"]
        T_MEN["respond_to_mention"]
        T_PURGE["purge_repo"]
        T_STALE["cleanup_stale_jobs"]
        T_IDX ~~~ T_PR ~~~ T_MEN ~~~ T_PURGE ~~~ T_STALE
    end

    subgraph INDEX["Indexing pipeline"]
        LOCK["pg_advisory_lock per repo"]
        CLONE["GitPython shallow fetch<br/>depth 1 · token by URL · retries"]
        TS["walker + tree-sitter chunker<br/>functions · classes · methods"]
        HASH{"content hash<br/>changed?"}
        EMB["embed via Ollama<br/>search_document · batch 16"]
        GB["graph builder<br/>replace-all + resolve calls"]
    end

    subgraph AGENT["LangGraph query agent"]
        START_N(("START"))
        IR["intent_router<br/>gpt-oss-20b · JSON"]
        RET["retrieval<br/>symbol filter or semantic top-8<br/>test penalty · cap 12"]
        GT["graph_traversal<br/>1-hop callers + callees"]
        REF["reflection<br/>gaps → follow-up queries"]
        SYN["synthesizer<br/>gpt-oss-120b streamed<br/>citation validation"]
        END_N(("END"))
    end

    subgraph LLM["LLM fallback chain"]
        direction LR
        GROQ_P["Groq preferred<br/>3 attempts"] -->|fails| GROQ_O["Groq other model"] -->|fails| OLL_LLM["Ollama qwen2.5:7b"]
    end

    OLLAMA["ollama :11434<br/>nomic-embed-text 768-d"]
    CHROMA[("chromadb :8000<br/>collection per repo · HNSW cosine")]

    subgraph PG["postgres :5432"]
        T_REPOS[("repos")]
        T_JOBS[("indexing_jobs")]
        T_PRC[("pr_comments")]
        T_QH[("query_history")]
    end

    subgraph VOL["volume /repos/owner/name"]
        SRC[["src/ shallow checkout"]]
        GDB[("graph.db<br/>symbols · call_edges · import_edges")]
    end

    %% Ingress
    GH -->|webhook POST| WH
    WH --> ROUTE
    ROUTE -->|"push / install: job row queued"| T_JOBS
    ROUTE -->|"push · PR · @codeagent · removal<br/>enqueue task"| REDIS
    REDIS --> WORKER
    USER --> FE
    USER -->|fetch + SSE| QAPI
    USER -->|open citation| FILE
    USER -->|add repository| OPS
    OPS -->|enqueue index_repo| REDIS

    %% Indexing
    T_IDX --> LOCK --> CLONE --> TS --> HASH
    CLONE -->|shallow fetch| GH_API
    CLONE --> SRC
    HASH -->|changed| EMB
    HASH -->|unchanged: skip| GB
    EMB -->|POST /api/embed| OLLAMA
    EMB -->|upsert · delete stale ids| CHROMA
    GB --> GDB
    GB -->|job complete · repo indexed| T_REPOS

    %% Agent graph with conditional edges
    QAPI -->|"stream_mode updates + custom"| START_N
    T_MEN -->|run_query| START_N
    START_N --> IR --> RET
    RET -->|intent is multi_hop| GT
    RET -->|direct_lookup or architectural| REF
    GT --> REF
    REF -->|"needs_more and iteration under 3"| RET
    REF -->|"sufficient, budget spent<br/>or fewer than 3 new chunks"| SYN
    SYN --> END_N
    END_N --> SSE_OUT
    END_N -->|record_query| T_QH
    T_MEN -->|reply with commit-pinned links| GH_API

    %% Agent data access
    RET -->|query embeddings| OLLAMA
    RET -->|top-k where repo| CHROMA
    GT -->|neighbours of frontier| GDB
    GT -->|get_by_ids| CHROMA
    IR -.-> LLM
    REF -.-> LLM
    SYN -.-> LLM
    GROQ_P -.-> GROQ_API
    OLL_LLM -.-> OLLAMA
    FILE --> SRC

    %% PR descriptions, purge, recovery
    T_PR -->|AST diff of changed symbols| TS
    T_PR -->|callers of changed symbols| GDB
    T_PR -->|"advisory lock per PR<br/>create or edit comment"| T_PRC
    T_PR -->|read files · post description| GH_API
    T_PURGE -->|delete collection| CHROMA
    T_PURGE -->|remove checkout + graph| VOL
    T_STALE -->|running over 30 min: failed| T_JOBS

    %% Database relationships
    T_REPOS -->|"1 to n · FK repo_id · cascade"| T_JOBS
    T_REPOS -->|"1 to n · unique repo_id + pr_number"| T_PRC
    T_REPOS -->|"1 to n · FK repo_id"| T_QH
```

---

## 5. Known Limitations and How to Fix Them

### Cross-repository questions
- **Today:** each repository has its own Chroma collection and its own graph file, and the agent is scoped to one repo per question. "How does the frontend call the payments service?" can't be answered when they live in separate repositories, and calls into an internal shared library are unresolved edges.
- **Production fix:**
  - a shared collection (or a federated query across collections) with `repo` as a metadata dimension, plus a router step that picks candidate repositories;
  - cross-repo symbol linking driven by dependency manifests (`package.json`, `pyproject.toml`, `go.mod`), so an import of `@acme/payments` resolves into the indexed `acme/payments` graph;
  - a service-level graph (HTTP routes, gRPC services, queue topics) extracted from code and configuration, so calls through the network become edges.

### Repositories larger than about 1M lines
- **Today:** every push re-walks and re-parses the entire checkout, and rewrites the whole graph in one transaction. Embedding is skipped for unchanged chunks, but walking, parsing and the graph rewrite are still proportional to the size of the repository. A single CPU-bound Ollama instance and a single-node Chroma become bottlenecks: the first index of `psf/requests` took about 8 minutes of CPU embedding.
- **Production fix:**
  - **Incremental indexing:** diff `before..after` from the push payload; re-parse only changed files; delete and re-insert only their symbols and edges; and re-resolve only edges whose callee names were touched.
  - **Parallelism:** shard parsing and embedding across a worker pool, with GPU embedding workers.
  - **Storage:** move vectors to a horizontally scalable store (Qdrant, or pgvector with partitioning), tune HNSW, and add a lexical index for exact identifier search.

### Non-English codebases
- **Today:** `nomic-embed-text` is trained mostly on English, so code whose identifiers, comments and docstrings are in other languages embeds less faithfully, and English questions about it retrieve worse. The LLM prompts are English too.
- **Production fix:**
  - **Embeddings:** a multilingual embedding model (for example `bge-m3` or `multilingual-e5-large`), chosen by MTEB results on code and multilingual retrieval.
  - **Lexical search:** hybrid BM25 plus vector retrieval, so exact identifiers match regardless of language.
  - **Prompts:** detect the repository's dominant natural language and answer in the asker's language.

### Dynamically generated or indirectly invoked code
- **Today:** the call graph is static and name-based, so it misses:
  - decorator registration (`@app.post("/webhook")`);
  - dependency injection;
  - `getattr` dispatch, reflection and plugin systems;
  - event emitters, ORMs that synthesise methods, and code generated at build time (protobuf stubs, OpenAPI clients) that isn't committed.

  Entry points such as FastAPI routes show "no callers", which is technically true and practically misleading.
- **Production fix:**
  - **Precise resolution:** binding-aware resolution with a language server (pyright or tsserver) or GitHub's stack-graphs, instead of bare-name matching.
  - **Framework rules:** resolvers that turn route decorators, Django URL configs and DI containers into graph edges.
  - **Generated code:** index build outputs, or the generator's inputs such as `.proto` files.
  - **Runtime evidence:** optionally merge traces from test coverage or production tracing to add edges static analysis can't see.

### Test files in retrieval
- **Today:** tests mirror the code they exercise, so they embed close to almost any question. A path-based penalty (+0.08 distance unless the question mentions tests) fixed the worst cases on `psf/requests`, but it's a heuristic: fixtures under non-standard paths still leak in, and legitimate questions about test behaviour depend on the keyword.
- **Production fix:**
  - store `is_test` as metadata at index time (path rules plus framework detection);
  - let the intent router decide whether tests are relevant, and filter rather than penalise;
  - add a cross-encoder reranker over the top 30–50 candidates, which also improves precision generally.

### Other limitations found while building and testing
- **No authentication on the web API.** Anyone who can reach port 8090 can list repositories, ask questions about private code and read indexed files. *Fix:* GitHub OAuth sign-in for the UI, and per-request authorisation that checks the user can access the repository (installation membership or the repository-permission API).
- **Name-based call resolution is deliberately conservative.** On `psf/requests`, 947 of 2,112 edges resolve. Ambiguous names stay unresolved rather than guessed, so some real call paths are missing from traversal. *Fix:* the precise-resolution work above.
- **Answers describe the default branch only.** A question on a PR is answered from `main` at the last indexed commit, not from the PR's changes. The mention reply was correct for `main` even while the PR changed that code. *Fix:* index PR heads into short-lived namespaces and route PR-context questions there.
- **Free-tier LLM throughput.** Groq allows about 8,000 tokens per minute per model, so consecutive questions queue for 30–50 s. *Fix:* a paid tier or self-hosted vLLM, a client-side token-bucket limiter with honest queue feedback in the UI, and caching repeated questions per commit.
- **Embedding context.** The served model accepts 2,048 tokens, so long chunks are embedded from their first ~6,000 characters. *Fix:* a longer-context embedding model, or embedding the sub-blocks of large functions separately while keeping one citation unit.
- **Redelivery delay after a worker crash.** Redis redelivers unacknowledged tasks only after the 1-hour `visibility_timeout`. *Fix:* a shorter timeout sized to the longest job, heartbeating, or RabbitMQ, whose acknowledgements are tied to the connection.
- **Retrieval quality isn't measured continuously.** The e2e suite checks that answers exist, cite something and are fast, not that they're correct. *Fix:* a golden set of questions with known relevant chunks per benchmark repository, tracking recall@k for retrieval and faithfulness (Ragas) for answers in CI.
- **Development on a OneDrive-synced folder.** OneDrive turns files into reparse points that Docker Desktop refuses as build context, and `docker compose up --build` then silently keeps the old image. *Fix:* keep the project outside synced folders. Until then, images are built by streaming the context through `tar`.

---

## Upgrades

### Token bucket rate limiting

**What it is.** Every signed-in user has a bucket of 8 tokens, stored in a Redis hash `ratelimit:{user_id}` with two fields, `tokens` and `last_refill`. Each question costs one token, and tokens flow back in at 0.05 per second (one every 20 seconds), never beyond 8.
- **Within budget:** the request proceeds.
- **Over budget:** the API returns `429` with a `Retry-After` header and a JSON body: `{"error": "Rate limit exceeded", "message": "...", "retry_after_seconds": 20}`.
- **Where it applies:** `POST /api/query` and `POST /api/query/stream`, sharing one bucket. The chat UI uses the stream endpoint, and both spend the same LLM quota, so limiting only one would have protected nothing.
- **Order of checks:** the limiter is a FastAPI dependency that itself depends on `get_current_user`. Session validation therefore runs first, a signed-out caller gets `401` rather than `429`, and nobody can drain someone else's bucket.

**Why a token bucket rather than the alternatives:**
- **Fixed window** ("3 per minute, counter reset on the minute"): it blocks a legitimate burst, and allows double the rate across a window boundary (3 at 0:59, 3 more at 1:00).
- **Sliding log:** it stores a timestamp per request, which is exact but costs memory per request.
- **Leaky bucket:** it *queues* excess requests and drains them at a fixed rate. For an interactive API that's wrong: the user should hear "not now, try in 20 seconds" immediately, not wait on a queue they can't see.
- **The token bucket** permits a burst up to capacity, then enforces the refill rate. That matches how people actually use a code Q&A tool: a few questions in a row, then reading.

**How the Lua script prevents races.**
- **The bug it prevents:** a naive implementation reads the bucket, computes, then writes, in three round trips. Two concurrent requests can both read "1 token left", both pass, and both write "0": one token, two requests served.
- **How Lua fixes it:** Redis executes a script to completion without running any other command in between. Reading the hash, adding the tokens earned since `last_refill`, deciding, and writing back happen as one indivisible step.
- **Shared across processes:** because the state lives in Redis, the same guarantee holds across any number of API processes.
- **Efficiency:** `register_script` sends it as `EVALSHA` (just the script's hash), falling back to `EVAL` the first time Redis hasn't cached it.
- **Measured:** 20 truly concurrent requests against a full bucket let **exactly 8** through.

**Why these parameters.** Groq's free tier allows roughly 8,000 tokens per minute *per model*, and one question uses about 3–6k tokens of the large model.
- **A burst of 8** covers a real exploratory session (a question, two follow-ups, a clarification) without friction.
- **3 per minute sustained** is about the most one user can ask before they'd start queueing behind Groq's own limit anyway.
- **Expiry:** the hash expires after an hour idle; a missing key simply means a full bucket.
- **Configuration:** both values are settings (`RATE_LIMIT_CAPACITY`, `RATE_LIMIT_REFILL_PER_SECOND`).

**Frontend.**
- **Reading the wait:** `RateLimitError` reads `retry_after_seconds` from the JSON body. `Retry-After` is also exposed through CORS, because browsers hide non-safelisted response headers from cross-origin JavaScript.
- **What the user sees:** a specific notice ("Rate limit reached. You can ask another question in 18 seconds.") and a disabled composer with a live countdown.
- **No auto-retry:** at zero it unlocks, and it never re-sends on its own; the logs confirm a single 429 and no follow-up request.

**Interview Q&A**
- *Why Lua instead of `WATCH`/`MULTI`?*
  - **A:** `WATCH` is optimistic locking: under contention transactions abort and must retry, and every retry is another round trip.
  - A script needs one round trip and never conflicts.
- *What happens if Redis is down?*
  - **A:** the limiter raises a domain error that maps to `503`, so it fails closed.
  - That's consistent with the rest of the system: sessions also live in Redis, so authentication would already be failing.
- *Where does "now" come from, and does that matter?*
  - **A:** the API process passes its clock, which is injectable, so tests advance time deterministically.
  - With several API hosts, clock skew of a second shifts refills slightly.
  - Having the script call Redis `TIME` removes that assumption, at the cost of test control.
- *Is this enough to protect the Groq quota?*
  - **A:** no. It's per user, so it stops one user starving everyone else, but N users can still sum to more than Groq allows.
  - A second, global bucket (or a token-weighted one charging estimated LLM tokens instead of 1 per question) would cap the total.
  - `@codeagent` mentions go through webhooks and aren't limited either.
- *Should failed queries refund the token?*
  - **A:** arguably yes for server-side failures; today a 409 or 503 still costs a token. A refund is one `HINCRBYFLOAT` capped at capacity.

### `/architecture` command

**What it does.** `/architecture`, `/arch` and explicit requests ("show me the architecture", "architecture diagram", "dependency graph", "visualize the codebase", "draw the architecture") return a Mermaid flowchart of the repository's modules: their sizes, their imports, and their cross-module calls.
- **Routing:** those phrasings are detected deterministically in the intent router *before* any model call. Fuzzier wording ("how is the codebase structured? draw it") is classified by the model, which now has a fourth intent, `architecture`, with few-shot examples.
- **The graph:** in LangGraph, `intent_router → architecture → END`. There's no retrieval, no reflection and no synthesis.

**Aggregation strategy.**
1. **Find the code's root.** Many repos wrap their code in a layout directory, so grouping by the literal top-level directory would collapse `psf/requests` into `src`, `docs` and `setup`. The node descends while a single directory holds at least 80% of the non-test symbols: `psf/requests` gives `src/requests/`, and `itsdangerous` gives `src/itsdangerous/`.
2. **Define modules.** A module is the first path segment below that root: a directory, or a file's stem (the package's own `__init__` is named after the package). Files outside the root keep their top-level segment (`docs`, `setup`). If that yields fewer than six modules (a monorepo whose root splits into just `backend/` and `frontend/`), the largest directory module is split into its children until it doesn't.
3. **Exclude tests,** using the same path rules as retrieval. A bare "contains `test`" check would wrongly drop files like `latest.py`.
4. **Select nodes:** the 30 modules with the most symbols. Smaller repos show every module, with no padding: `itsdangerous` shows exactly its 9.
5. **Import edges:** each import statement is mapped to a module when its path starts with a trailing part of the module's name. So `requests.models`, `.models` and `from requests import models` all reach `models`, and `agent.state` reaches `backend/agent`. Self-imports are dropped.
6. **Call edges:** resolved calls are aggregated between modules, keeping pairs with at least 2 calls and no import edge already (to avoid drawing the same relationship twice).
7. **Limits:** the 60 heaviest edges are kept.
8. **Valid Mermaid:** node IDs are sanitised, and names Mermaid treats as syntax (`end`, `class`, `style`…) get a prefix. Labels read `name<br/>(N symbols)`. Imports are drawn as solid arrows without labels (dozens of identical "imports" labels made a 60-edge graph unreadable), calls as dotted `-.->|N calls|`, and the answer carries a one-line legend.

**Why no LLM.** The diagram is a *query*, not a judgement. Every node and edge is a fact already sitting in the code graph, so generating it in Python makes it:
- **reproducible:** the same commit always gives the same diagram;
- **instant and free:** no model call, no quota;
- **unable to hallucinate:** nothing appears that isn't in the graph.

A model could only add plausible-looking structure that isn't there. The test suite proves the node is LLM-free: it replaces every LLM and embedding entry point the agent uses with one that raises an error, and `/architecture` still completes.

**How the frontend renders it.**
- **Detection:** the answer's markdown renderer sends fenced ` ```mermaid ` blocks to `MermaidDiagram` instead of the syntax highlighter, so raw diagram syntax is never shown. While an answer is still streaming, a half-written diagram shows a placeholder.
- **Lazy loading:** `mermaid` is loaded on first use with a dynamic `import()`. It's large and touches the DOM at import time, so it stays out of the server render and the main bundle.
- **Safety:** it renders with `securityLevel: "strict"`, because module names come from repository paths, which are untrusted input.
- **Readability:** `useMaxWidth: false` keeps the diagram at its natural size inside a horizontally scrolling container, so a 30-node graph isn't shrunk into unreadability.
- **Download:** "Download as SVG" serialises the rendered `<svg>`'s `outerHTML` into a Blob and downloads it.
- **On GitHub:** GitHub renders Mermaid natively, so the same answer posted as an `@codeagent` reply appears as a diagram there too.

**Limitations of static graph analysis for architecture.**
- **Imports aren't runtime dependencies.** Dependency injection, plugin registries, framework wiring (route decorators, signal handlers) and dynamic dispatch create real dependencies that no import shows. The reverse also happens: an import used only for type hints looks like a dependency.
- **Calls are resolved by name, conservatively.** Ambiguous calls stay unresolved, so call edges undercount.
- **Directories are a proxy for modules.** If a codebase is layered by concern across directories (or crams everything into one), the diagram shows its file layout, not its logical architecture.
- **Language and process boundaries are invisible.** A Next.js page calling a FastAPI endpoint over HTTP, or services talking over a queue, produce no edge.
- **Missing pieces:** generated code that isn't committed doesn't appear, and capping at 30 nodes hides the long tail of small modules.
- **Edge weight measures frequency, not importance.** It counts import statements or call sites, so one critical call can rank below many trivial ones.

**Interview Q&A**
- *How would you show the architecture of a 2M-line monorepo?*
  - **A:** hierarchically. First draw top-level services or packages with aggregated edges, then let the user drill into one node, which re-runs the same aggregation scoped to that subtree.
  - The root-finding and split logic already works on any subtree.
- *How would you capture runtime dependencies static analysis misses?*
  - **A:** merge in runtime evidence: OpenTelemetry traces or test-coverage call graphs for real call edges, plus framework-specific extractors (routes, DI containers, message topics) that turn configuration into edges.
- *Why put a deterministic node inside an LLM agent graph at all?*
  - **A:** the router is the single entry point for every question, from the web UI and from GitHub mentions alike, so one conditional edge gives both a diagram path.
  - Agent frameworks are state machines, and not every node has to call a model.

## Upgrade Batch 2

### D3 force-directed architecture graph

The Mermaid diagram from Batch 1 is gone. `/architecture` now returns the same module graph as data (`visualization: {type: "architecture_graph", data: {nodes, edges, …}}`), and the browser draws it with D3. The answer text is a summary of under 100 words from one fast-model call. This corrects Batch 1's "no LLM involved": the graph is still built without a model, and if the model call fails a template sentence replaces the summary, so the graph always arrives.

**Why force-directed instead of Dagre (layered).**
- **Dagre assumes a DAG.** It ranks nodes into layers by edge direction. Real module graphs have cycles (`models ⇄ sessions` in requests), and Dagre breaks them by reversing edges. That gives arrows pointing "up" that read as layering violations that don't exist.
- **Layering hides the shape.** Dagre puts a hub with 12 importers in a row with its leaves. A force layout pulls a hub's neighbours around it, so coupling clusters show up without any extra encoding.
- **Interaction.** Drag, zoom and tooltips are natural on a live simulation. A static Dagre layout would need a re-layout pass after every drag.
- **Cost:** a force layout has no "reading direction". Arrowheads and edge width carry direction and weight instead.

**Parameter choice.**

| Force | Value | Why |
|---|---|---|
| link distance | 120 | Leaves room for two labels (name and symbol count) between linked nodes at radius 20–45. |
| link strength | 0.8 | Close to rigid, so linked modules stay together instead of being pushed apart by charge. |
| charge | −400 | Strong enough to separate 15 nodes in a 600 px frame without throwing leaves to the edges. |
| collide | radius + 20 | Labels sit below the circle; +20 keeps them from overlapping the neighbour's circle. |
| x/y gravity | 0.05 | Added during testing: `forceCenter` only shifts the mean, so modules with no edges (`next.config`, `postcss.config`) drifted ~1,500 px away and the fit-to-view shrank everything to 0.3×. |

Node radius is a linear scale on `symbol_count` (20–45 px). Import edges get 1–4 px width by count. Call edges stay 1 px and dashed, because resolved calls are a lower-confidence signal than import statements.

**Classification strategy.** Each module is typed by tokens in its name, not by substrings. The name is split on `/ _ - .`, then checked in order:

1. **entry:** a token is `main`, `app`, `server`, `wsgi` or `asgi`.
2. **storage:** a token is `db`, `repo`, `store` or similar, or starts with `database`, `storage`, `cache`, `model` or `schema`.
3. **utility:** a token starts with `util`, `helper`, `common`, `shared`, `config`, `setting`, `constant` or `core`.
4. **core:** everything else.

Tokens rather than substrings because `_internal_utils` must be utility while `feedback` (which contains `db`) must not be storage. Entry modules are always kept when the graph is capped at 15 nodes, even when small. They are where a reader starts.

**Non-determinism and the fix.** Force layouts are iterative and depend on initial positions, so the same graph can come out rotated or mirrored between renders. That makes screenshots and "it was on the left yesterday" conversations unreliable. Three things make it repeatable:
- **Stable input order:** the backend sorts nodes by `(-symbol_count, name)` and edges by `(-count, kind, source, target)`, so ties never reorder.
- **Seeded randomness:** d3-force v3 places nodes on a deterministic phyllotaxis spiral and uses a seeded LCG (`simulation.randomSource`) for jitter, so the same input in the same order gives the same layout.
- **Fit-to-view:** after the simulation settles, the view is zoomed to the bounding box, so the frame size doesn't change what is visible.

Residual variation: a different container width changes the centre force's target, and user drags persist until re-render. The layout stays the same up to translation.

**Interview Q:** *Why not react-force-graph?*
- **A:** it bundles a canvas/WebGL renderer, and that's the wrong trade at 15 nodes:
  - **Export:** canvas output can't become a crisp, editable SVG download.
  - **Styling:** nodes aren't DOM elements, so they can't be styled with CSS or reached by accessibility tools.
  - **Control:** the forces and render loop are wrapped behind its own props.
- It earns its weight at thousands of nodes. For 15 nodes and 40 edges, SVG plus `d3-force` gives full control of markers, dashes, labels, legend and serialisation in about 300 lines.
- The scaling answer: switch to canvas (or WebGL via a library like that) past roughly 1–2k nodes, where SVG DOM cost dominates.

**Limitation found:** an `@codeagent /architecture` mention on GitHub now posts only the prose summary. The graph is web-only because GitHub comments can't run D3. Rendering a static SVG server-side, or a Mermaid fallback for GitHub replies only, would restore it there.

### GitHub-powered repository browser

"Add repository" no longer takes a typed `owner/name`. It opens a browser of the user's own GitHub repositories, split into **App installed** (index or re-index here) and **App not installed** (link to install the App). Indexing progress is polled live and the sidebar updates without a reload.

**App JWT vs user OAuth token for installation data.**
- **The repo list comes from the user's token** (`GET /user/repos`), so it is exactly what GitHub shows that person: owned, collaborator and org repos, never more.
- **"Installed" is decided from the App side:** `GET /app/installations` with the App JWT, then `GET /installation/repositories` with each installation's token. The user-token alternative, `GET /user/installations/{id}/repositories`, returns only repos the user *and* the installation can both see. It needs one call per installation the user can access, and it answers "can this user see it", not "is the App installed".
- **Cost is bounded:** only installations whose account owns one of the user's repos are queried, so cost scales with the user's orgs, not with every installation of the App.
- **Measured on this deployment:** the user token listed 24 repos, and the App's only installation covers 1 of them (`Yuvraj-018/NEXUS`, "selected repositories"). So 1 is shown as installed and 23 as available.

**Five-minute cache and staleness.** The GitHub part of the answer is cached per user in Redis (`user_repos:{user_id}`).
- **Fresh window:** a copy younger than 5 minutes is served as is. Measured: about 10.5 s cold versus 3 ms cached. Most of the cold time is a Docker DNS problem (below).
- **Staleness is bounded three ways:**
  - **Index status is never cached.** It is joined from Postgres on every request, so a finishing index job shows immediately.
  - **Queuing an index deletes the cache.** That is the moment a user has most likely just installed the App.
  - **Refresh skips the fresh copy.** The modal's Refresh button sends `refresh=true`. The footer says "Installed the App? Refresh."
- **Rate limits:** the copy is kept for an hour past freshness. It is served (flagged `source: "stale"`) only when GitHub rate-limits a refresh. With no copy at all, the API answers 429 with `Retry-After` taken from `X-RateLimit-Reset`. GitHub 401 maps to 401, which sends the user back through sign-in.
- **What can still be stale:** a repo created, renamed or newly shared on GitHub stays invisible for up to 5 minutes unless the user presses Refresh.

**Pagination strategy.**
- **Follow GitHub's `Link: rel="next"` URLs** instead of computing `page=N`. GitHub's links carry the cursor and query, and stay correct if the endpoint switches to cursor pagination.
- **Request size:** `per_page=100` (the maximum), with a hard cap of 500 repos (5 requests).
- **Truncation:** past the cap the response sets `truncated: true`, and the UI says "showing your 500 most recently updated". Sorting by `updated` makes the cap keep the repos the user is likely to want.
- **Same helper everywhere:** installations and installation repositories use it too.

**Tests:** `tests/github_repos_test.py`, 14/14:
- auth, install URL and input validation;
- pagination across 3 mocked pages, and the cap;
- GitHub 401 maps to 401;
- rate limit: 429 with `Retry-After` when uncached, stale copy when cached;
- live cache behaviour: two rapid opens make one GitHub fetch, and `refresh=true` bypasses the cache;
- the installed/available split;
- index-triggered invalidation.

**Environment finding: slow DNS inside Docker.** Resolving `api.github.com` takes about 4 s inside the backend container with the default address family, against 45 ms for IPv4 only and 0.19 s for a whole request from the host. Docker Desktop's resolver stalls on the IPv6 (AAAA) query. Every cold GitHub call from the backend pays this: permission checks, token exchange and this browser. Fixing it in the Docker network config (a `dns:` server in compose, or disabling IPv6 lookups) would cut the cold repo load from ~10 s to ~2 s.
