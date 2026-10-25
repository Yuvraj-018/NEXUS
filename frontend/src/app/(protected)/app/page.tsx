"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { MarkGithubIcon, ThreeBarsIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import type { CitationTarget } from "@/components/app/AnswerMarkdown";
import { Chat, type Message } from "@/components/app/Chat";
import { CodeViewer } from "@/components/app/CodeViewer";
import { Sidebar } from "@/components/app/Sidebar";
import { STATUS_LABEL, StatusDot } from "@/components/app/StatusDot";
import { UserMenu } from "@/components/user-menu";
import { listRepos, RateLimitError, streamQuery, type Repo } from "@/lib/api";

type AssistantMessage = Extract<Message, { role: "assistant" }>;

const newId = () => Math.random().toString(36).slice(2);

export default function Workspace() {
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [threads, setThreads] = useState<Record<string, Message[]>>({});
  const [streaming, setStreaming] = useState(false);
  const [viewer, setViewer] = useState<{ repoId: string; target: CitationTarget } | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [cooldownUntil, setCooldownUntil] = useState<number | null>(null);
  const abort = useRef<AbortController | null>(null);

  const refresh = useCallback(async () => {
    try {
      const list = await listRepos();
      setRepos(list);
      setLoadError(null);
      setSelectedId((current) => current ?? list.find((r) => r.index_status === "complete")?.id ?? list[0]?.id ?? null);
      return list;
    } catch {
      setLoadError("Cannot reach the NEXUS API. Is the backend running on port 8090?");
      return [];
    }
  }, []);

  // Poll quickly while anything is indexing so status dots move without a reload.
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    const tick = async () => {
      const list = await refresh();
      if (stopped) return;
      const busy = list.some((r) => r.index_status === "indexing" || r.index_status === "pending");
      timer = setTimeout(tick, busy ? 4000 : 30000);
    };
    tick();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [refresh]);

  const repo = repos?.find((r) => r.id === selectedId) ?? null;
  const emptyMessage = loadError ?? (repos === null ? "Loading repositories…" : "No repositories yet. Use “Add repository” to index one.");
  const messages = (selectedId && threads[selectedId]) || [];

  function updateAssistant(repoId: string, id: string, change: (m: AssistantMessage) => AssistantMessage) {
    setThreads((prev) => ({
      ...prev,
      [repoId]: (prev[repoId] ?? []).map((m) => (m.id === id && m.role === "assistant" ? change(m) : m)),
    }));
  }

  async function ask(question: string) {
    if (!repo) return;
    const repoId = repo.id;
    const answerId = newId();
    setThreads((prev) => ({
      ...prev,
      [repoId]: [
        ...(prev[repoId] ?? []),
        { id: newId(), role: "user", text: question },
        { id: answerId, role: "assistant", text: "", stages: [], citations: [], status: "streaming" },
      ],
    }));
    const controller = new AbortController();
    abort.current = controller;
    setStreaming(true);
    try {
      for await (const event of streamQuery(repo.full_name, question, controller.signal)) {
        if (event.event === "status") {
          updateAssistant(repoId, answerId, (m) => ({ ...m, stages: [...m.stages, event.data] }));
        } else if (event.event === "token") {
          updateAssistant(repoId, answerId, (m) => ({ ...m, text: m.text + event.data.text }));
        } else if (event.event === "done") {
          updateAssistant(repoId, answerId, (m) => ({
            ...m,
            text: event.data.final_answer,
            citations: event.data.citations,
            result: event.data,
            status: "done",
          }));
        } else if (event.event === "error") {
          updateAssistant(repoId, answerId, (m) => ({ ...m, status: "error", error: event.data.detail }));
        }
      }
    } catch (err) {
      if (err instanceof RateLimitError) {
        setCooldownUntil(Date.now() + err.retryAfter * 1000);
        updateAssistant(repoId, answerId, (m) => ({ ...m, status: "rate_limited", error: err.message }));
        return;
      }
      const stopped = controller.signal.aborted;
      updateAssistant(repoId, answerId, (m) => ({
        ...m,
        status: stopped ? "stopped" : "error",
        error: stopped ? undefined : err instanceof Error ? err.message : "The request failed.",
      }));
    } finally {
      setStreaming(false);
      abort.current = null;
    }
  }

  function selectRepo(id: string) {
    if (streaming) abort.current?.abort();
    setSelectedId(id);
    setViewer(null);
    setDrawerOpen(false);
  }

  return (
    <div className="flex h-svh overflow-hidden bg-background">
      <div className="hidden md:block">
        <Sidebar repos={repos ?? []} loading={repos === null} selectedId={selectedId} loadError={loadError} onSelect={selectRepo} onAdded={async (id) => { await refresh(); selectRepo(id); }} />
      </div>
      {drawerOpen && (
        <div className="fixed inset-0 z-40 flex md:hidden">
          <Sidebar repos={repos ?? []} loading={repos === null} selectedId={selectedId} loadError={loadError} onSelect={selectRepo} onAdded={async (id) => { await refresh(); selectRepo(id); }} />
          <button type="button" aria-label="Close menu" className="flex-1 bg-black/70" onClick={() => setDrawerOpen(false)} />
        </div>
      )}

      <main className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 shrink-0 items-center gap-3 border-b border-border px-4">
          <Button variant="ghost" size="icon" className="md:hidden" onClick={() => setDrawerOpen(true)} aria-label="Open repositories">
            <ThreeBarsIcon />
          </Button>
          {repo ? (
            <>
              <div className="min-w-0 flex-1">
                <p className="truncate font-mono text-sm text-foreground">{repo.full_name}</p>
                <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <StatusDot status={repo.index_status} /> {STATUS_LABEL[repo.index_status]} · {repo.default_branch}
                </p>
              </div>
              <Button variant="ghost" size="icon" asChild>
                <a href={`https://github.com/${repo.full_name}`} target="_blank" rel="noreferrer" aria-label={`${repo.full_name} on GitHub`}>
                  <MarkGithubIcon size={18} />
                </a>
              </Button>
            </>
          ) : (
            <p className="flex-1 text-sm text-muted-foreground">{emptyMessage}</p>
          )}
          <span aria-hidden className="mx-1 h-6 w-px bg-border" />
          <UserMenu />
        </header>
        {repo ? (
          <Chat
            key={repo.id}
            repo={repo}
            messages={messages}
            streaming={streaming}
            onSend={ask}
            onStop={() => abort.current?.abort()}
            onCite={(target) => setViewer({ repoId: repo.id, target })}
            cooldownUntil={cooldownUntil}
          />
        ) : (
          <div className="flex flex-1 items-center justify-center p-6 text-center text-muted-foreground">
            {emptyMessage}
          </div>
        )}
      </main>

      {viewer && (
        <div className="fixed inset-0 z-50 md:static md:z-auto md:w-[46%] md:max-w-3xl md:border-l md:border-border">
          <CodeViewer repoId={viewer.repoId} target={viewer.target} onClose={() => setViewer(null)} />
        </div>
      )}
    </div>
  );
}
