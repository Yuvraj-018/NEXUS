import { codeToHtml } from "shiki";
import { REPO_URL } from "@/lib/constants";
import { CopyButton } from "./CopyButton";

interface InstallStep {
  title: string;
  body: React.ReactNode;
  code?: { lang: string; text: string; file?: string };
}

const C = ({ children }: { children: React.ReactNode }) => (
  <code className="rounded border border-border bg-raised px-1.5 py-px font-mono text-[0.85em] text-foreground">{children}</code>
);

const STEPS: InstallStep[] = [
  {
    title: "Clone and configure",
    body: <>You need Docker (about 8 GB of RAM for the full stack) and a free Groq API key.</>,
    code: { lang: "bash", text: `git clone ${REPO_URL}.git\ncd NEXUS\ncp .env.example .env` },
  },
  {
    title: "Register the GitHub App",
    body: (
      <>
        Under <em>Settings → Developer settings → GitHub Apps</em>, create an app with Contents read, Pull requests and
        Issues read &amp; write, and Metadata read. Subscribe to Push, Pull request, Issue comment and Pull request review
        comment. Point the webhook at <C>https://&lt;public-host&gt;/webhook</C> and save the private key as{" "}
        <C>backend/keys/github-app.pem</C>.
      </>
    ),
    code: {
      lang: "bash",
      file: ".env",
      text: `GITHUB_APP_ID=1234567\nGITHUB_WEBHOOK_SECRET=<output of: openssl rand -hex 32>\nGROQ_API_KEY=gsk_...\nPOSTGRES_PASSWORD=changeme   # use the same value inside POSTGRES_URL`,
    },
  },
  {
    title: "Start the stack",
    body: (
      <>
        Postgres, Redis, Ollama, ChromaDB, the API and the Celery worker come up together. The first start pulls{" "}
        <C>nomic-embed-text</C> and the local fallback model.
      </>
    ),
    code: {
      lang: "bash",
      text: `docker compose up -d --build\n# with an NVIDIA GPU for Ollama:\ndocker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build\ncurl localhost:8090/api/health`,
    },
  },
  {
    title: "Expose the webhook",
    body: <>For local development, tunnel port 8090 and use the public URL (with /webhook) in the App settings.</>,
    code: { lang: "bash", text: "ngrok http 8090" },
  },
  {
    title: "Install the App on your repositories",
    body: (
      <>
        Installing the App registers each repository and starts indexing; every push to the default branch re-indexes
        what changed. Public repositories can also be indexed without installing:
      </>
    ),
    code: {
      lang: "bash",
      text: `curl -X POST localhost:8090/api/repos/index \\\n  -H "Content-Type: application/json" \\\n  -d '{"repo_full_name": "psf/requests"}'`,
    },
  },
  {
    title: "Ask",
    body: (
      <>
        Run the web app, or comment <C>@codeagent</C> followed by a question on any issue or pull request. New pull
        requests get a description automatically.
      </>
    ),
    code: { lang: "bash", text: "cd frontend\nnpm install\nnpm run dev   # http://localhost:3000/app" },
  },
];

const ENDPOINTS: [string, string, string][] = [
  ["POST", "/webhook", "GitHub App webhook receiver, HMAC-SHA256 verified"],
  ["POST", "/api/repos/index", "Register a repository and queue indexing"],
  ["GET", "/api/repos", "Registered repositories and their index status"],
  ["GET", "/api/repos/{id}/status", "Chunk count, graph size, last indexed commit, job history"],
  ["GET", "/api/repos/{id}/file", "A file from the indexed checkout, for opening citations"],
  ["POST", "/api/query", "Answer with citations as one JSON response"],
  ["POST", "/api/query/stream", "Server-Sent Events: agent stages, answer tokens, final citations"],
  ["GET", "/api/health", "Postgres, Redis, ChromaDB and Ollama checked individually"],
];

async function CodeBlock({ lang, text, file }: { lang: string; text: string; file?: string }) {
  const html = await codeToHtml(text, { lang, theme: "github-dark-default" });
  return (
    <div className="mt-4 overflow-hidden rounded-lg border border-border bg-black">
      <div className="flex items-center justify-between border-b border-border px-3 py-1">
        <span className="font-mono text-xs text-muted-foreground">{file ?? lang}</span>
        <CopyButton text={text} />
      </div>
      <div className="overflow-x-auto px-4 py-3" dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  );
}

export async function InstallGuide() {
  return (
    <section id="install" className="mx-auto max-w-6xl px-4 py-24 sm:px-6">
      <div className="grid gap-12 md:grid-cols-[1fr_2fr]">
        <div>
          <p className="font-mono text-sm text-orange">Installation</p>
          <h2 className="mt-3 text-3xl font-semibold tracking-tight text-white sm:text-4xl">Running in six steps</h2>
          <p className="mt-3 leading-relaxed text-muted-foreground">
            Everything runs on your machine or server. Only the language model call leaves it, and that falls back to a
            local model when Groq is unavailable.
          </p>
        </div>
        <ol className="space-y-12">
          {STEPS.map((step, i) => (
            <li key={step.title} className="grid grid-cols-[2.5rem_1fr]">
              <span className="font-mono text-sm leading-7 text-orange">{String(i + 1).padStart(2, "0")}</span>
              <div className="min-w-0">
                <h3 className="text-lg font-semibold text-white">{step.title}</h3>
                <p className="mt-2 leading-relaxed text-muted-foreground">{step.body}</p>
                {step.code && <CodeBlock {...step.code} />}
              </div>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}

export function ApiReference() {
  return (
    <section id="api" className="mx-auto max-w-6xl px-4 pb-24 sm:px-6">
      <p className="font-mono text-sm text-orange">HTTP API</p>
      <h2 className="mt-3 text-3xl font-semibold tracking-tight text-white sm:text-4xl">Everything the UI uses</h2>
      <div className="mt-8 overflow-x-auto rounded-lg border border-border">
        <table className="w-full min-w-[560px] text-left text-sm">
          <tbody>
            {ENDPOINTS.map(([method, path, description]) => (
              <tr key={path + method} className="border-b border-border last:border-0">
                <td className="w-20 px-4 py-3 font-mono text-xs text-orange">{method}</td>
                <td className="px-4 py-3 font-mono text-[0.8rem] text-foreground">{path}</td>
                <td className="px-4 py-3 text-muted-foreground">{description}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
