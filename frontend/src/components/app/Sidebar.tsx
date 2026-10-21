"use client";

import Link from "next/link";
import { RepoIcon } from "@primer/octicons-react";
import { Logo } from "@/components/Logo";
import type { Repo } from "@/lib/api";
import { cn } from "@/lib/utils";
import { AddRepoDialog } from "./AddRepoDialog";
import { STATUS_LABEL, StatusDot, timeAgo } from "./StatusDot";

interface SidebarProps {
  repos: Repo[];
  selectedId: string | null;
  loadError: string | null;
  loading: boolean;
  onSelect: (id: string) => void;
  onAdded: (id: string) => void;
}

export function Sidebar({ repos, selectedId, loadError, loading, onSelect, onAdded }: SidebarProps) {
  return (
    <aside className="flex h-full w-72 shrink-0 flex-col border-r border-border bg-surface">
      <div className="flex h-14 items-center border-b border-border px-4">
        <Link href="/" aria-label="NEXUS home">
          <Logo />
        </Link>
      </div>
      <p className="px-4 pt-5 pb-2 text-xs font-medium text-muted-foreground">Repositories</p>
      <nav className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
        {loadError && <p className="px-2 py-2 text-sm text-destructive">{loadError}</p>}
        {!loadError && loading && <p className="px-2 py-2 text-sm text-muted-foreground">Loading…</p>}
        {!loadError && !loading && repos.length === 0 && (
          <p className="px-2 py-2 text-sm text-muted-foreground">No repositories yet. Add one to start indexing.</p>
        )}
        <ul className="space-y-0.5">
          {repos.map((repo) => {
            const [owner, name] = repo.full_name.split("/");
            const selected = repo.id === selectedId;
            return (
              <li key={repo.id}>
                <button
                  type="button"
                  onClick={() => onSelect(repo.id)}
                  className={cn(
                    "group flex w-full items-start gap-2.5 rounded-md px-2.5 py-2 text-left transition-colors",
                    selected ? "bg-raised" : "hover:bg-raised/60",
                  )}
                  aria-current={selected ? "true" : undefined}
                >
                  <RepoIcon size={16} className={cn("mt-0.5 shrink-0", selected ? "text-orange" : "text-muted-foreground")} />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm">
                      <span className="text-muted-foreground">{owner}/</span>
                      <span className="font-medium text-foreground">{name}</span>
                    </span>
                    <span className="mt-0.5 flex items-center gap-1.5 text-xs text-muted-foreground">
                      <StatusDot status={repo.index_status} />
                      {repo.index_status === "complete"
                        ? `${repo.chunk_count.toLocaleString()} chunks · ${timeAgo(repo.indexed_at)}`
                        : STATUS_LABEL[repo.index_status]}
                    </span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </nav>
      <div className="border-t border-border p-3">
        <AddRepoDialog onAdded={onAdded} />
      </div>
    </aside>
  );
}
