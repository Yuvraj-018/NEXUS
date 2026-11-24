"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircleFillIcon,
  GlobeIcon,
  LinkExternalIcon,
  LockIcon,
  SearchIcon,
  SyncIcon,
  XCircleFillIcon,
} from "@primer/octicons-react";
import { STATUS_LABEL, StatusDot, timeAgo } from "@/components/app/StatusDot";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  getInstallUrl,
  getRepoStatus,
  indexRepo,
  listGitHubRepos,
  RateLimitError,
  type GitHubRepo,
  type GitHubRepoList,
  type IndexJob,
  type IndexStatus,
} from "@/lib/api";

const POLL_MS = 5000;
const JOB_STATUS: Record<IndexJob["status"], IndexStatus> = {
  queued: "pending",
  running: "indexing",
  complete: "complete",
  failed: "failed",
};

interface AddRepoModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** A repo was queued or finished indexing: the workspace reloads its list. */
  onIndexed: (repoId: string) => void;
  /** "Open in chat" on a finished repo. */
  onOpen: (repoId: string) => void;
}

interface Progress {
  repoId: string | null;
  status: IndexStatus;
  error?: string;
}

export function AddRepoModal({ open, onOpenChange, onIndexed, onOpen }: AddRepoModalProps) {
  const [data, setData] = useState<GitHubRepoList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [query, setQuery] = useState("");
  const [installUrl, setInstallUrl] = useState<string | null>(null);
  const [progress, setProgress] = useState<Record<string, Progress>>({});
  const timers = useRef<Map<string, ReturnType<typeof setInterval>>>(new Map());

  const stopPolling = useCallback(() => {
    timers.current.forEach(clearInterval);
    timers.current.clear();
  }, []);

  const track = useCallback(
    (fullName: string, repoId: string) => {
      if (timers.current.has(fullName)) return;
      let last: IndexStatus | null = null;
      const timer = setInterval(async () => {
        try {
          // The newest job, not the repo row: a re-indexed repo reads "complete" until the worker starts.
          const { repo, jobs } = await getRepoStatus(repoId);
          const job = jobs[0];
          const status = job ? JOB_STATUS[job.status] : repo.index_status;
          setProgress((p) => ({ ...p, [fullName]: { repoId, status, error: job?.error_message ?? undefined } }));
          if (status !== last) onIndexed(repoId); // keeps the sidebar's dot in step
          last = status;
          if (status === "complete" || status === "failed") {
            clearInterval(timer);
            timers.current.delete(fullName);
          }
        } catch {
          // A missed poll is retried on the next tick.
        }
      }, POLL_MS);
      timers.current.set(fullName, timer);
    },
    [onIndexed],
  );

  const load = useCallback(
    async (refresh: boolean) => {
      setLoading(true);
      setError(null);
      try {
        const list = await listGitHubRepos(refresh);
        setData(list);
        for (const repo of list.installed) {
          if (repo.repo_id && (repo.index_status === "pending" || repo.index_status === "indexing")) {
            setProgress((p) => ({ ...p, [repo.full_name]: { repoId: repo.repo_id, status: repo.index_status! } }));
            track(repo.full_name, repo.repo_id);
          }
        }
        if (list.available[0]) {
          getInstallUrl(list.available[0].full_name).then(({ url }) => setInstallUrl(url), () => setInstallUrl(null));
        }
      } catch (err) {
        // A 401 (GitHub sign-in expired) never lands here: authFetch sends the user to /login.
        if (err instanceof RateLimitError) {
          setError(`GitHub's rate limit was reached. Try again in ${err.retryAfter}s.`);
        } else {
          setError(err instanceof Error ? err.message : "Could not load your repositories.");
        }
      } finally {
        setLoading(false);
      }
    },
    [track],
  );

  // One fetch per modal session; the backend cache makes reopening cheap.
  useEffect(() => {
    if (!open) return;
    load(false);
    return () => {
      stopPolling();
      setData(null);
      setProgress({});
      setQuery("");
    };
  }, [open, load, stopPolling]);

  async function startIndexing(repo: GitHubRepo) {
    setProgress((p) => ({ ...p, [repo.full_name]: { repoId: repo.repo_id, status: "pending" } }));
    try {
      const { repo_id } = await indexRepo(repo.full_name, repo.installation_id);
      setProgress((p) => ({ ...p, [repo.full_name]: { repoId: repo_id, status: "pending" } }));
      onIndexed(repo_id);
      track(repo.full_name, repo_id);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not queue indexing.";
      setProgress((p) => ({ ...p, [repo.full_name]: { repoId: repo.repo_id, status: "failed", error: message } }));
    }
  }

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const match = (r: GitHubRepo) =>
      !needle || [r.full_name, r.description ?? "", r.language ?? ""].some((v) => v.toLowerCase().includes(needle));
    return { installed: data?.installed.filter(match) ?? [], available: data?.available.filter(match) ?? [] };
  }, [data, query]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[85vh] flex-col gap-0 border-border bg-surface p-0 sm:max-w-2xl">
        <DialogHeader className="border-b border-border p-5">
          <DialogTitle>Add a repository</DialogTitle>
          <DialogDescription>
            Your GitHub repositories. Index any repo the NEXUS App is installed on; install it to add the rest.
          </DialogDescription>
          <div className="mt-3 flex gap-2">
            <div className="relative flex-1">
              <SearchIcon size={14} className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-muted-foreground" />
              <Input
                autoFocus
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Filter repositories"
                aria-label="Filter repositories"
                className="pl-8"
              />
            </div>
            <Button variant="outline" onClick={() => load(true)} disabled={loading} aria-label="Refresh from GitHub">
              <SyncIcon className={loading ? "animate-spin" : undefined} /> Refresh
            </Button>
          </div>
        </DialogHeader>

        <div className="min-h-0 flex-1 overflow-y-auto p-5" aria-busy={loading}>
          {error ? (
            <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-sm">
              <p className="text-destructive">{error}</p>
              <Button size="sm" variant="outline" className="mt-3" onClick={() => load(false)}>
                Try again
              </Button>
            </div>
          ) : !data ? (
            <ul className="space-y-2" aria-label="Loading repositories">
              {Array.from({ length: 5 }, (_, i) => (
                <li key={i} className="h-[68px] animate-pulse rounded-lg border border-border bg-raised/50" />
              ))}
            </ul>
          ) : data.installed.length + data.available.length === 0 ? (
            <p className="py-10 text-center text-sm text-muted-foreground">GitHub returned no repositories for your account.</p>
          ) : filtered.installed.length + filtered.available.length === 0 ? (
            <p className="py-10 text-center text-sm text-muted-foreground">No repositories match “{query}”.</p>
          ) : (
            <div className="space-y-6">
              <Section title="App installed" count={filtered.installed.length}>
                {filtered.installed.map((repo) => (
                  <RepoCard key={repo.full_name} repo={repo} progress={progress[repo.full_name]}>
                    <InstalledAction
                      repo={repo}
                      progress={progress[repo.full_name]}
                      onIndex={() => startIndexing(repo)}
                      onOpen={(id) => {
                        onOpen(id);
                        onOpenChange(false);
                      }}
                    />
                  </RepoCard>
                ))}
                {filtered.installed.length === 0 && (
                  <p className="text-sm text-muted-foreground">The NEXUS App is not installed on any repository shown.</p>
                )}
              </Section>
              <Section title="App not installed" count={filtered.available.length}>
                {filtered.available.map((repo) => (
                  <RepoCard key={repo.full_name} repo={repo}>
                    {installUrl ? (
                      <Button size="sm" variant="outline" asChild>
                        <a href={installUrl} target="_blank" rel="noreferrer">
                          Install GitHub App <LinkExternalIcon />
                        </a>
                      </Button>
                    ) : (
                      <Button size="sm" variant="outline" disabled>
                        Install GitHub App <LinkExternalIcon />
                      </Button>
                    )}
                  </RepoCard>
                ))}
              </Section>
              {data.truncated && (
                <p className="text-xs text-faint">Showing your 500 most recently updated repositories.</p>
              )}
            </div>
          )}
        </div>
        {data && (
          <p className="border-t border-border px-5 py-3 text-xs text-faint">
            {data.source === "stale" ? "GitHub is rate-limiting requests; showing an earlier copy. " : ""}
            Fetched from GitHub {timeAgo(new Date(data.fetched_at * 1000).toISOString())}. Installed the App? Refresh.
          </p>
        )}
      </DialogContent>
    </Dialog>
  );
}

function Section({ title, count, children }: { title: string; count: number; children: React.ReactNode }) {
  return (
    <section aria-label={title}>
      <h3 className="mb-2 text-xs font-medium text-muted-foreground">
        {title} <span className="text-faint">· {count}</span>
      </h3>
      <ul className="space-y-2">{children}</ul>
    </section>
  );
}

function RepoCard({ repo, progress, children }: { repo: GitHubRepo; progress?: Progress; children: React.ReactNode }) {
  const status = progress?.status ?? repo.index_status;
  return (
    <li className="flex items-center gap-3 rounded-lg border border-border bg-background px-3.5 py-3" data-repo={repo.full_name}>
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm">
          <span className="text-muted-foreground">{repo.owner}/</span>
          <span className="font-medium text-foreground">{repo.name}</span>
        </p>
        <p className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1">
            {repo.private ? <LockIcon size={12} /> : <GlobeIcon size={12} />}
            {repo.private ? "Private" : "Public"}
          </span>
          {repo.language && <span>{repo.language}</span>}
          {repo.updated_at && <span>Updated {timeAgo(repo.updated_at)}</span>}
          {status && (
            <span className="inline-flex items-center gap-1.5">
              <StatusDot status={status} />
              {status === "complete" && repo.chunk_count && !progress ? `${repo.chunk_count.toLocaleString()} chunks` : STATUS_LABEL[status]}
            </span>
          )}
        </p>
        {progress?.error && <p className="mt-1 text-xs text-destructive">{progress.error}</p>}
      </div>
      {children}
    </li>
  );
}

function InstalledAction({
  repo,
  progress,
  onIndex,
  onOpen,
}: {
  repo: GitHubRepo;
  progress?: Progress;
  onIndex: () => void;
  onOpen: (repoId: string) => void;
}) {
  if (progress?.status === "pending" || progress?.status === "indexing") {
    return (
      <Button size="sm" variant="outline" disabled>
        <SyncIcon className="animate-spin" /> {progress.status === "pending" ? "Queued" : "Indexing…"}
      </Button>
    );
  }
  if (progress?.status === "complete" && progress.repoId) {
    const repoId = progress.repoId;
    return (
      <Button size="sm" onClick={() => onOpen(repoId)}>
        <CheckCircleFillIcon /> Open in chat
      </Button>
    );
  }
  if (progress?.status === "failed") {
    return (
      <Button size="sm" variant="outline" onClick={onIndex}>
        <XCircleFillIcon className="text-destructive" /> Retry
      </Button>
    );
  }
  return (
    <Button size="sm" variant={repo.indexed ? "outline" : "default"} onClick={onIndex}>
      {repo.indexed ? "Re-index" : "Index"}
    </Button>
  );
}
