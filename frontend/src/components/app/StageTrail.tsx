"use client";

import { useState } from "react";
import { ChevronDownIcon, ChevronRightIcon } from "@primer/octicons-react";
import type { QueryResult, StageEvent } from "@/lib/api";
import { cn } from "@/lib/utils";

const INTENT_LABEL: Record<string, string> = {
  direct_lookup: "direct lookup",
  multi_hop: "multi-hop flow",
  architectural: "architectural question",
  architecture: "architecture diagram",
};

function withArticle(label: string): string {
  return `${/^[aeiou]/i.test(label) ? "an" : "a"} ${label}`;
}

function describe(stage: StageEvent): string {
  switch (stage.stage) {
    case "intent":
      if (stage.intent === "architecture") return "Architecture request: reading the code graph";
      return stage.target_symbol
        ? `Looking up ${stage.target_symbol} (${INTENT_LABEL[stage.intent] ?? stage.intent})`
        : `Classified as ${withArticle(INTENT_LABEL[stage.intent] ?? stage.intent)}, ${stage.queries.length} searches planned`;
    case "retrieval":
      return `Retrieved ${stage.new_chunks} new code chunks`;
    case "traversal":
      return `Followed the call graph, +${stage.added} callers and callees`;
    case "reflection":
      return stage.needs_more ? `Missing pieces, searching again: ${stage.note}` : "Enough context to answer";
    case "synthesis":
      return "Answer complete";
    case "architecture":
      return "Grouped symbols into modules, linked their imports and calls, summarised the result";
  }
}

interface StageTrailProps {
  stages: StageEvent[];
  streaming: boolean;
  result?: QueryResult;
}

export function StageTrail({ stages, streaming, result }: StageTrailProps) {
  const [open, setOpen] = useState(false);
  if (stages.length === 0 && streaming) {
    return <TrailLine text="Reading the question…" active />;
  }
  if (!streaming && result) {
    const seconds = `${(result.latency_ms / 1000).toFixed(1)}s`;
    const summary = (
      result.intent === "architecture"
        ? [INTENT_LABEL.architecture, "from the code graph", seconds]
        : [
            INTENT_LABEL[result.intent] ?? result.intent,
            `${result.iterations + 1} retrieval round${result.iterations ? "s" : ""}`,
            `${result.chunks_considered} chunks`,
            seconds,
          ]
    ).join(" · ");
    return (
      <div className="mb-3">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="inline-flex items-center gap-1 font-mono text-xs text-muted-foreground hover:text-foreground"
          aria-expanded={open}
        >
          {open ? <ChevronDownIcon size={14} /> : <ChevronRightIcon size={14} />}
          {summary}
        </button>
        {open && (
          <ol className="mt-2 space-y-1 border-l border-border pl-3">
            {stages.map((stage, i) => (
              <TrailLine key={i} text={describe(stage)} />
            ))}
          </ol>
        )}
      </div>
    );
  }
  return (
    <ol className="mb-3 space-y-1">
      {stages.map((stage, i) => (
        <TrailLine key={i} text={describe(stage)} active={streaming && i === stages.length - 1 && stage.stage !== "synthesis"} />
      ))}
    </ol>
  );
}

function TrailLine({ text, active }: { text: string; active?: boolean }) {
  return (
    <li className={cn("flex items-start gap-2 font-mono text-xs", active ? "text-foreground" : "text-muted-foreground")}>
      <span className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", active ? "animate-pulse bg-orange" : "bg-faint")} />
      <span className="min-w-0 break-words">{text}</span>
    </li>
  );
}
