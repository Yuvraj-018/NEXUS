import { cn } from "@/lib/utils";

export function LogoMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 24 24" aria-hidden className={cn("size-5", className)}>
      <path d="M6 6 L18 12 L6 18" fill="none" stroke="var(--border)" strokeWidth="1.6" />
      <path d="M6 6 V18" fill="none" stroke="var(--border)" strokeWidth="1.6" />
      <circle cx="6" cy="6" r="2.6" fill="var(--foreground)" />
      <circle cx="6" cy="18" r="2.6" fill="var(--foreground)" />
      <circle cx="18" cy="12" r="3.2" fill="var(--orange)" />
    </svg>
  );
}

export function Logo({ className }: { className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-2 font-semibold tracking-tight", className)}>
      <LogoMark />
      NEXUS
    </span>
  );
}
