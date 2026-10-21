import type { IndexStatus } from "@/lib/api";
import { cn } from "@/lib/utils";

const STYLE: Record<IndexStatus, string> = {
  complete: "bg-success",
  indexing: "bg-orange animate-pulse",
  pending: "bg-faint",
  failed: "bg-destructive",
};

export const STATUS_LABEL: Record<IndexStatus, string> = {
  complete: "Indexed",
  indexing: "Indexing…",
  pending: "Queued",
  failed: "Indexing failed",
};

export function StatusDot({ status, className }: { status: IndexStatus; className?: string }) {
  return <span aria-label={STATUS_LABEL[status]} className={cn("inline-block size-2 shrink-0 rounded-full", STYLE[status], className)} />;
}

export function timeAgo(iso: string | null): string {
  if (!iso) return "never";
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  const units: [number, string][] = [[86400, "d"], [3600, "h"], [60, "m"]];
  for (const [size, unit] of units) {
    if (seconds >= size) return `${Math.floor(seconds / size)}${unit} ago`;
  }
  return "just now";
}
