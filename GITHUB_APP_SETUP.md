# GitHub App Setup

1. **Create the app:** GitHub → Settings → Developer settings → GitHub Apps → *New GitHub App*.
2. **Webhook:**
   - Webhook URL: `https://<public-host>/webhook`. For local development, expose port 8090 with `smee.io`, `ngrok http 8090` or `cloudflared tunnel --url http://localhost:8090`.
   - Webhook secret: generate one (`openssl rand -hex 32`) and put the same value in `.env` as `GITHUB_WEBHOOK_SECRET`.
3. **Repository permissions:**
   - Contents: **Read-only**
   - Pull requests: **Read and write** (to post PR descriptions)
   - Issues: **Read and write** (to answer `@codeagent` mentions)
   - Metadata: **Read-only** (mandatory)
4. **Subscribe to events:** `Push`, `Pull request`, `Issue comment`, `Pull request review comment`.
   GitHub delivers `installation` and `installation_repositories` events to every app automatically, so you don't need to subscribe to them.
5. **Create the app**, then:
   - Copy the **App ID** into `.env` as `GITHUB_APP_ID`.
   - Under *Private keys*, click *Generate a private key* and save the `.pem` file as `backend/keys/github-app.pem`. Compose mounts it read-only at `/app/keys/github-app.pem`.
6. **Install the app** (*Install App* tab) on the repositories you want indexed. The `installation.created` webhook registers each repository and queues its first indexing job.
