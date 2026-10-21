"use client";

import { useRef, type ComponentType } from "react";
import { gsap } from "gsap";
import { useGSAP } from "@gsap/react";
import { cn } from "@/lib/utils";
import { MentionMock, PullRequestMock, SearchMock } from "./mocks";
import { useSmootherReady } from "./SmoothScroll";

interface Feature {
  kicker: string;
  title: string;
  body: string;
  points: string[];
  Visual: ComponentType;
}

const FEATURES: Feature[] = [
  {
    kicker: "Search",
    title: "Search anything in a repo",
    body: "Ask in plain English. NEXUS finds the functions that matter, follows what they call and who calls them, and answers with the file and line range behind every claim. Click a citation and the code opens at those lines.",
    points: [
      "Direct lookups, multi-hop flows and architecture questions",
      "Citations are checked against the retrieved code; invented paths are dropped",
    ],
    Visual: SearchMock,
  },
  {
    kicker: "Pull requests",
    title: "Pull requests that explain themselves",
    body: "Every pull request gets a review-ready description: which functions and classes were added, changed or removed, and which callers elsewhere in the codebase are affected. Push again and the same comment updates in place.",
    points: ["Symbol-level diff from the syntax tree, not the raw patch", "Impact taken from the call graph"],
    Visual: PullRequestMock,
  },
  {
    kicker: "Onboarding",
    title: "Learn a codebase by asking",
    body: "Mention @codeagent in any issue or pull request. New teammates can ask how a subsystem works and get an answer grounded in the default branch, with links to the exact lines on GitHub.",
    points: ["Works where the team already talks", "Answers pinned to the indexed commit"],
    Visual: MentionMock,
  },
];

function FeatureRow({ feature, index }: { feature: Feature; index: number }) {
  const row = useRef<HTMLDivElement>(null);
  const ready = useSmootherReady();
  const reverse = index % 2 === 1;

  useGSAP(
    () => {
      if (!ready) return;
      const mm = gsap.matchMedia();
      mm.add("(prefers-reduced-motion: no-preference)", () => {
        const tl = gsap.timeline({
          scrollTrigger: { trigger: row.current, start: "top 78%", toggleActions: "play none none reverse" },
        });
        tl.from("[data-copy]", { x: reverse ? 40 : -40, opacity: 0, duration: 0.8, ease: "power3.out" })
          .from("[data-visual]", { x: reverse ? -40 : 40, opacity: 0, duration: 0.8, ease: "power3.out" }, "<0.1")
          .from("[data-step]", { y: 14, opacity: 0, duration: 0.5, ease: "power2.out", stagger: 0.18 }, "-=0.35");
      });
      return () => mm.revert();
    },
    { scope: row, dependencies: [ready] },
  );

  return (
    <div
      ref={row}
      className="grid items-center gap-10 py-16 md:grid-cols-2 md:gap-16 md:py-24"
    >
      <div data-copy className={cn(reverse && "md:order-2")}>
        <p className="font-mono text-sm text-orange">
          0{index + 1} · {feature.kicker}
        </p>
        <h2 className="mt-3 text-3xl font-semibold tracking-tight text-white sm:text-4xl">{feature.title}</h2>
        <p className="mt-4 leading-relaxed text-muted-foreground">{feature.body}</p>
        <ul className="mt-6 space-y-2.5 text-sm">
          {feature.points.map((point) => (
            <li key={point} className="flex gap-3 text-foreground">
              <span className="mt-2 size-1.5 shrink-0 rounded-full bg-orange" />
              {point}
            </li>
          ))}
        </ul>
      </div>
      <div data-visual className={cn("min-w-0", reverse && "md:order-1")}>
        <feature.Visual />
      </div>
    </div>
  );
}

export function Features() {
  return (
    <section id="features" className="mx-auto max-w-6xl px-4 sm:px-6">
      {FEATURES.map((feature, i) => (
        <FeatureRow key={feature.title} feature={feature} index={i} />
      ))}
    </section>
  );
}
