"use client";

import { useRef } from "react";
import Link from "next/link";
import { gsap } from "gsap";
import { useGSAP } from "@gsap/react";
import { ArrowRightIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import { scrollToSection } from "./SmoothScroll";

const QUESTIONS = [
  "what happens when a user resets their password?",
  "how is authentication structured here?",
  "who calls prepare_body, and why?",
  "walk me through a webhook from GitHub to the database",
];

export function Hero() {
  const root = useRef<HTMLElement>(null);
  const typed = useRef<HTMLSpanElement>(null);

  useGSAP(
    () => {
      gsap.from("[data-hero]", { y: 24, opacity: 0, duration: 0.9, ease: "power3.out", stagger: 0.09 });

      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || !typed.current) return;
      const el = typed.current;
      const state = { chars: 0 };
      const cycle = gsap.timeline({ repeat: -1, delay: 0.8 });
      for (const question of QUESTIONS) {
        cycle
          .call(() => {
            state.chars = 0;
          })
          .to(state, {
            chars: question.length,
            duration: question.length * 0.035,
            ease: "none",
            onUpdate: () => {
              el.textContent = question.slice(0, Math.round(state.chars));
            },
          })
          .to({}, { duration: 1.8 })
          .to(state, {
            chars: 0,
            duration: 0.35,
            ease: "power1.in",
            onUpdate: () => {
              el.textContent = question.slice(0, Math.round(state.chars));
            },
          });
      }
    },
    { scope: root },
  );

  return (
    <section ref={root} className="relative mx-auto flex min-h-[92svh] max-w-6xl flex-col justify-center px-4 pt-24 pb-16 sm:px-6">
      <p data-hero className="font-mono text-sm text-muted-foreground">
        A self-hosted GitHub App for understanding code
      </p>
      <h1 data-hero className="mt-5 max-w-4xl text-4xl font-semibold leading-[1.05] tracking-tight text-white sm:text-6xl lg:text-7xl">
        Ask your codebase.
        <br />
        Get answers with <span className="text-orange">receipts</span>.
      </h1>
      <p data-hero className="mt-6 max-w-2xl text-base leading-relaxed text-muted-foreground sm:text-lg">
        NEXUS indexes a repository function by function, follows the call graph, and answers in plain English with the
        exact file and line behind every claim: in a web chat, on every pull request, and wherever someone writes{" "}
        <code className="font-mono text-foreground">@codeagent</code>.
      </p>
      <div data-hero className="mt-9 flex flex-wrap items-center gap-3">
        <Button asChild size="lg" className="h-11 px-5 text-[0.95rem]">
          <Link href="/app">
            Open NEXUS <ArrowRightIcon />
          </Link>
        </Button>
        <Button
          variant="outline"
          size="lg"
          className="h-11 px-5 text-[0.95rem]"
          onClick={() => scrollToSection("#install")}
        >
          Install it on your repos
        </Button>
      </div>
      <div
        data-hero
        className="mt-14 flex max-w-2xl items-center gap-3 rounded-lg border border-border bg-surface px-4 py-3 font-mono text-sm"
        aria-label="Example questions"
      >
        <span className="shrink-0 text-orange">@codeagent</span>
        <span className="min-w-0 truncate text-foreground">
          <span ref={typed}>{QUESTIONS[0]}</span>
          <span className="ml-0.5 inline-block h-4 w-[7px] translate-y-0.5 animate-pulse bg-orange" />
        </span>
      </div>
    </section>
  );
}
