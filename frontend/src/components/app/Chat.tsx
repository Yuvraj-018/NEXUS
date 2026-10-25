"use client";

import { useEffect, useRef, useState } from "react";
import { PaperAirplaneIcon, SquareFillIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import type { Citation, QueryResult, Repo, StageEvent } from "@/lib/api";
import { cn } from "@/lib/utils";
import { AnswerMarkdown, type CitationTarget } from "./AnswerMarkdown";
import { StageTrail } from "./StageTrail";
import { STATUS_LABEL } from "./StatusDot";

export type Message =
  | { id: string; role: "user"; text: string }
  | {
      id: string;
      role: "assistant";
      text: string;
      stages: StageEvent[];
      citations: Citation[];
      status: "streaming" | "done" | "error" | "stopped" | "rate_limited";
      error?: string;
      result?: QueryResult;
    };

const SUGGESTIONS = [
  "How is this repository structured?",
  "Walk me through what happens when a request comes in.",
  "Which functions are the main entry points?",
];

interface ChatProps {
  repo: Repo;
  messages: Message[];
  streaming: boolean;
  onSend: (text: string) => void;
  onStop: () => void;
  onCite: (target: CitationTarget) => void;
  /** Epoch ms when the per-user rate limit allows the next question; null when not limited. */
  cooldownUntil: number | null;
}

function useSecondsLeft(until: number | null): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!until) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, [until]);
  return until ? Math.max(0, Math.ceil((until - now) / 1000)) : 0;
}

export function Chat({ repo, messages, streaming, onSend, onStop, onCite, cooldownUntil }: ChatProps) {
  const [draft, setDraft] = useState("");
  const scroller = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const ready = repo.index_status === "complete" || repo.indexed_at !== null;
  const secondsLeft = useSecondsLeft(cooldownUntil);
  // No auto-retry: the composer just unlocks when the bucket has a token again.
  const canAsk = ready && secondsLeft === 0;

  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages]);

  useEffect(() => {
    const el = input.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [draft]);

  function send(text: string) {
    const question = text.trim();
    if (!question || streaming || !canAsk) return;
    onSend(question);
    setDraft("");
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div ref={scroller} className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto w-full max-w-3xl px-4 py-8 sm:px-6">
          {messages.length === 0 ? (
            <div className="pt-[12vh]">
              <h1 className="text-2xl font-semibold tracking-tight text-white sm:text-3xl">
                Ask anything about <span className="font-mono text-orange">{repo.full_name.split("/")[1]}</span>
              </h1>
              <p className="mt-2 text-muted-foreground">
                {ready
                  ? "Answers cite the exact files and lines they come from. Click a citation to open the code."
                  : `${STATUS_LABEL[repo.index_status]} You can ask once the first index completes.`}
              </p>
              {ready && (
                <div className="mt-8 flex flex-col gap-2">
                  {SUGGESTIONS.map((s) => (
                    <button
                      key={s}
                      type="button"
                      onClick={() => send(s)}
                      disabled={!canAsk}
                      className="rounded-lg disabled:cursor-not-allowed disabled:opacity-50 border border-border px-4 py-3 text-left text-sm text-muted-foreground transition-colors hover:border-[#3a3a3a] hover:bg-surface hover:text-foreground"
                    >
                      {s}
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-8">
              {messages.map((m) =>
                m.role === "user" ? (
                  <div key={m.id} className="rounded-lg bg-question px-4 py-3 whitespace-pre-wrap text-foreground">
                    {m.text}
                  </div>
                ) : (
                  <div key={m.id}>
                    <StageTrail stages={m.stages} streaming={m.status === "streaming"} result={m.result} />
                    {m.text && (
                      <AnswerMarkdown
                        text={m.text}
                        onCite={onCite}
                        streaming={m.status === "streaming"}
                        diagramName={`${repo.full_name.replace("/", "-")}-architecture`}
                      />
                    )}
                    {m.status === "streaming" && m.text && (
                      <span className="inline-block h-4 w-[7px] translate-y-0.5 animate-pulse bg-orange" aria-hidden />
                    )}
                    {m.status === "error" && <p className="mt-2 text-sm text-destructive">{m.error}</p>}
                    {m.status === "stopped" && <p className="mt-2 font-mono text-xs text-faint">Stopped.</p>}
                    {m.status === "rate_limited" && (
                      <p role="status" className="rounded-lg border border-attention/40 bg-attention/10 px-4 py-3 text-sm text-attention">
                        {m.error}
                      </p>
                    )}
                  </div>
                ),
              )}
            </div>
          )}
        </div>
      </div>

      <div className="border-t border-border bg-background px-4 py-4 sm:px-6">
        <form
          className="mx-auto flex max-w-3xl items-end gap-2 rounded-xl border border-input bg-surface px-3 py-2 transition-colors focus-within:border-[#3a3a3a] focus-within:bg-question"
          onSubmit={(e) => {
            e.preventDefault();
            send(draft);
          }}
        >
          <textarea
            ref={input}
            rows={1}
            value={draft}
            disabled={!canAsk}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                send(draft);
              }
            }}
            placeholder={
              !ready
                ? "Waiting for the first index…"
                : secondsLeft > 0
                  ? `Rate limit reached. You can ask again in ${secondsLeft}s`
                  : `Ask about ${repo.full_name}…`
            }
            className="max-h-[200px] min-h-[36px] flex-1 resize-none bg-transparent py-1.5 text-[0.95rem] text-foreground outline-none placeholder:text-faint disabled:cursor-not-allowed"
            aria-label="Question"
          />
          {streaming ? (
            <Button type="button" size="icon" variant="secondary" onClick={onStop} aria-label="Stop generating">
              <SquareFillIcon size={12} />
            </Button>
          ) : (
            <Button type="submit" size="icon" disabled={!draft.trim() || !canAsk} aria-label="Send question">
              <PaperAirplaneIcon size={14} />
            </Button>
          )}
        </form>
        <p
          className={cn("mx-auto mt-2 max-w-3xl text-center text-xs", secondsLeft > 0 ? "text-attention" : "text-faint")}
          aria-live="polite"
        >
          {secondsLeft > 0
            ? `Rate limit reached · next question in ${secondsLeft}s`
            : "Enter to send · Shift+Enter for a new line"}
        </p>
      </div>
    </div>
  );
}
