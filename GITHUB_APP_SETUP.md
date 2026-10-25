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
7. **Enable web sign-in.** The web UI signs users in with the same App:
   - **Callback URL:** under *General → Identifying and authorizing users*, set it to `http://localhost:8090/auth/callback` (it must match `OAUTH_REDIRECT_URI` exactly).
   - **Credentials:** copy the App's **Client ID** and generate a **client secret**, then put them in `.env` as `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`.
   - **Session key:** set `JWT_SECRET_KEY` to a random value (`python -c "import secrets; print(secrets.token_hex(32))"`). It encrypts the GitHub tokens held in sessions.

   Users can then sign in at `http://localhost:3000/login`. Each user sees only the repositories their own GitHub account can read.
