"use client";

import { createContext, useContext, useState, type ReactNode } from "react";
import { gsap } from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";
import { ScrollSmoother } from "gsap/ScrollSmoother";
import { useGSAP } from "@gsap/react";

gsap.registerPlugin(ScrollTrigger, ScrollSmoother, useGSAP);

// ScrollSmoother must exist before any ScrollTrigger is created, but React runs child effects first,
// so sections wait for this flag before building their scroll animations.
const SmootherReady = createContext(false);
export const useSmootherReady = () => useContext(SmootherReady);

export function scrollToSection(hash: string) {
  const smoother = ScrollSmoother.get();
  if (smoother) smoother.scrollTo(hash, true, "top 72px");
  else document.querySelector(hash)?.scrollIntoView({ behavior: "smooth" });
}

export function SmoothScroll({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false);

  useGSAP(() => {
    const mm = gsap.matchMedia();
    // matchMedia only runs the callback when at least one condition matches, so both states are listed.
    mm.add(
      { motion: "(prefers-reduced-motion: no-preference)", reduce: "(prefers-reduced-motion: reduce)" },
      (context) => {
        const smoother = context.conditions?.reduce
          ? null
          : ScrollSmoother.create({ wrapper: "#smooth-wrapper", content: "#smooth-content", smooth: 1.1, effects: true, smoothTouch: 0.1 });
        setReady(true);
        document.fonts?.ready.then(() => ScrollTrigger.refresh());
        return () => smoother?.kill();
      },
    );
    return () => mm.revert();
  });

  return (
    <SmootherReady.Provider value={ready}>
      <div id="smooth-wrapper">
        <div id="smooth-content">{children}</div>
      </div>
    </SmootherReady.Provider>
  );
}
