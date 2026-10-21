"use client";

import { useEffect, useRef, useState } from "react";
import { LinkExternalIcon, XIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import { getFile, type RepoFile } from "@/lib/api";
import { highlight } from "@/lib/highlight";
import type { CitationTarget } from "./AnswerMarkdown";

interface CodeViewerProps {
  repoId: string;
  target: CitationTarget;
  onClose: () => void;
}

export function CodeViewer({ repoId, target, onClose }: CodeViewerProps) {
  const [file, setFile] = useState<RepoFile | null>(null);
  const [html, setHtml] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const body = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let cancelled = false;
    setHtml(null);
    setError(null);
    getFile(repoId, target.path)
      .then(async (loaded) => {
        if (cancelled) return;
        setFile(loaded);
        const rendered = await highlight(loaded.content, loaded.language, { start: target.start, end: target.end });
        if (!cancelled) setHtml(rendered);
      })
      .catch((err) => !cancelled && setError(err instanceof Error ? err.message : "Could not load the file."));
    return () => {
      cancelled = true;
    };
  }, [repoId, target.path, target.start, target.end]);

  useEffect(() => {
    if (!html) return;
    body.current?.querySelector(".line.cited")?.scrollIntoView({ block: "center" });
  }, [html]);

  return (
    <section className="flex h-full min-w-0 flex-col bg-surface" aria-label={`Source of ${target.path}`}>
      <header className="flex h-14 shrink-0 items-center gap-3 border-b border-border px-4">
        <div className="min-w-0 flex-1">
          <p className="truncate font-mono text-sm text-foreground">{target.path}</p>
          <p className="font-mono text-xs text-orange">
            L{target.start}-L{target.end}
            {file && <span className="text-faint"> · {file.commit_sha.slice(0, 7)}</span>}
          </p>
        </div>
        {file && (
          <Button variant="ghost" size="sm" asChild>
            <a href={`${file.github_url}#L${target.start}-L${target.end}`} target="_blank" rel="noreferrer">
              <LinkExternalIcon /> GitHub
            </a>
          </Button>
        )}
        <Button variant="ghost" size="icon" onClick={onClose} aria-label="Close code viewer">
          <XIcon />
        </Button>
      </header>
      <div ref={body} className="code-lines min-h-0 flex-1 overflow-auto py-3 pr-4">
        {error && <p className="px-4 text-sm text-destructive">{error}</p>}
        {!error && !html && <p className="px-4 font-mono text-xs text-muted-foreground">Loading {target.path}…</p>}
        {html && <div dangerouslySetInnerHTML={{ __html: html }} />}
      </div>
    </section>
  );
}
