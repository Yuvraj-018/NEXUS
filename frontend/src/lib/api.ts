export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8090";

export type IndexStatus = "pending" | "indexing" | "complete" | "failed";

export interface Repo {
  id: string;
  full_name: string;
  default_branch: string;
  index_status: IndexStatus;
  chunk_count: number;
  indexed_at: string | null;
  installation_id: number | null;
}

export interface Citation {
  file_path: string;
  start_line: number;
  end_line: number;
  name: string;
  snippet: string;
}

export interface RepoFile {
  path: string;
  content: string;
  language: string;
  commit_sha: string;
  github_url: string;
}

export type StageEvent =
  | { stage: "intent"; intent: string; target_symbol: string; queries: string[] }
  | { stage: "retrieval"; new_chunks: number }
  | { stage: "traversal"; added: number }
  | { stage: "reflection"; needs_more: boolean; note: string }
  | { stage: "synthesis" };

export interface QueryResult {
  final_answer: string;
  citations: Citation[];
  intent: string;
  iterations: number;
  chunks_considered: number;
  latency_ms: number;
}

export type StreamEvent =
  | { event: "status"; data: StageEvent }
  | { event: "token"; data: { text: string } }
  | { event: "done"; data: QueryResult }
  | { event: "error"; data: { detail: string; error: string } };

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_URL}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail ?? `Request failed with ${response.status}`);
  }
  return response.json() as Promise<T>;
}

export const listRepos = () => request<Repo[]>("/api/repos");

export const indexRepo = (repo_full_name: string) =>
  request<{ repo_id: string; job_id: string }>("/api/repos/index", {
    method: "POST",
    body: JSON.stringify({ repo_full_name }),
  });

export const getFile = (repoId: string, path: string) =>
  request<RepoFile>(`/api/repos/${repoId}/file?path=${encodeURIComponent(path)}`);

/** POSTs the question and yields Server-Sent Events as they arrive (EventSource cannot POST). */
export async function* streamQuery(
  repo_full_name: string,
  query: string,
  signal: AbortSignal,
): AsyncGenerator<StreamEvent> {
  const response = await fetch(`${API_URL}/api/query/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repo_full_name, query }),
    signal,
  });
  if (!response.ok || !response.body) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail ?? `Query failed with ${response.status}`);
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) !== -1) {
      const frame = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      let event = "message";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event: ")) event = line.slice(7);
        else if (line.startsWith("data: ")) data += line.slice(6);
      }
      if (data) yield { event, data: JSON.parse(data) } as StreamEvent;
    }
  }
}
