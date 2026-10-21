# Codebase Intelligence Agent

A self-hosted GitHub App with an API that indexes repositories with AST-aware chunking. It answers questions about the code with citations and writes PR descriptions.

## Run

```bash
cp .env.example .env            # fill in GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET, GROQ_API_KEY, POSTGRES_PASSWORD
docker compose up -d --build    # add -f docker-compose.gpu.yml for NVIDIA GPU passthrough to Ollama
curl localhost:8090/api/health
```

The first start pulls `nomic-embed-text`, plus `qwen2.5:7b` unless `OLLAMA_PULL_LLM=false`. The backend waits until the embedding model is ready.
GitHub App registration is covered in [GITHUB_APP_SETUP.md](GITHUB_APP_SETUP.md).

## Web UI

`docker compose up` also serves the UI on <http://localhost:3000>: a landing page with the animated architecture, and the chat at `/app`. For frontend development:

```bash
cd frontend && npm install && npm run dev
```

## Authentication

The UI and every `/api/*` route except `/api/health` require signing in with GitHub (see step 7 of [GITHUB_APP_SETUP.md](GITHUB_APP_SETUP.md)).
- **Sessions:** server-side in Redis, sent as an HttpOnly cookie.
- **Per-repo access:** checked against GitHub with the user's own token, cached for 15 minutes, and denied whenever GitHub can't be reached.
- **Webhooks:** `/webhook` is authenticated by its HMAC signature instead.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/webhook` | GitHub App webhook receiver (HMAC-SHA256 verified) |
| POST | `/api/repos/index` | `{"repo_full_name": "psf/requests"}`: register a repo and queue indexing (public repos work without an installation) |
| GET | `/api/repos` | Registered repos and their index status |
| GET | `/api/repos/{id}/status` | Chunk count, graph size, last indexed commit, job history |
| POST | `/api/query` | `{"repo_full_name": "...", "query": "..."}`: answer with citations |
| GET | `/api/health` | Checks Postgres, Redis, ChromaDB and Ollama separately (no sign-in needed) |
| GET | `/auth/login`, `/auth/callback`, `/auth/logout`, `/auth/me` | GitHub sign-in flow and current user |

## Verify

Send a signed test webhook. It should return `200 {"pong": true}`:

```bash
BODY='{"zen":"test"}'; SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$GITHUB_WEBHOOK_SECRET" | sed 's/^.* //'); curl -s -X POST localhost:8090/webhook -H "X-GitHub-Event: ping" -H "X-Hub-Signature-256: sha256=$SIG" -d "$BODY"
```

Run the end-to-end suite. It indexes `psf/requests`, runs 5 queries and generates a PR description:

```bash
docker compose exec backend python -m tests.e2e_test
```
