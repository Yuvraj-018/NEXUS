"use client";

import { useEffect, useId, useRef, useState } from "react";
import { DownloadIcon, ScreenFullIcon, ScreenNormalIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

type Mermaid = typeof import("mermaid").default;

let loader: Promise<Mermaid> | null = null;

// Loaded on first use: mermaid is ~1 MB and touches the DOM at import time, so it must stay out of both the
// server render and the main bundle.
function loadMermaid(): Promise<Mermaid> {
  loader ??= import("mermaid").then(({ default: mermaid }) => {
    mermaid.initialize({
      startOnLoad: false,
      // "strict" escapes HTML in labels: module names come from repository paths, which are untrusted.
      securityLevel: "strict",
      theme: "base",
      fontFamily: '"Mona Sans Variable", ui-sans-serif, system-ui, sans-serif',
      flowchart: { curve: "basis", padding: 20, useMaxWidth: false },
      themeVariables: {
        background: "#0b0b0b",
        primaryColor: "#141414",
        primaryTextColor: "#e6edf3",
        primaryBorderColor: "#3a3a3a",
        lineColor: "#5c636b",
        secondaryColor: "#1e1e1e",
        tertiaryColor: "#0b0b0b",
        edgeLabelBackground: "#0b0b0b",
        fontSize: "14px",
      },
    });
    return mermaid;
  });
  return loader;
}

export function MermaidDiagram({ code, filename = "architecture" }: { code: string; filename?: string }) {
  const container = useRef<HTMLDivElement>(null);
  const [svg, setSvg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Fit gives the overview; actual size keeps labels readable and scrolls in both directions. Neither clips.
  const [fit, setFit] = useState(true);
  const id = `mermaid-${useId().replace(/[^a-zA-Z0-9]/g, "")}`;

  useEffect(() => {
    let cancelled = false;
    setError(null);
    loadMermaid()
      .then((mermaid) => mermaid.render(id, code))
      .then(({ svg: rendered }) => !cancelled && setSvg(rendered))
      .catch((err) => {
        console.error("Mermaid render error:", err);
        if (!cancelled) setError("Could not render the architecture diagram.");
      });
    return () => {
      cancelled = true;
    };
  }, [code, id]);

  function download() {
    const element = container.current?.querySelector("svg");
    if (!element) return;
    // Export at natural size whichever view is on screen.
    const clone = element.cloneNode(true) as SVGSVGElement;
    clone.removeAttribute("style");
    const blob = new Blob([clone.outerHTML], { type: "image/svg+xml" });
    const url = URL.createObjectURL(blob);
    const link = Object.assign(document.createElement("a"), { href: url, download: `${filename}.svg` });
    link.click();
    URL.revokeObjectURL(url);
  }

  if (error) return <p className="my-4 text-sm text-destructive">{error}</p>;

  return (
    <figure className="my-4">
      <div
        ref={container}
        className={cn("rounded-lg border border-border bg-surface p-4", fit ? "overflow-hidden" : "max-h-[75vh] overflow-auto")}
        aria-label="Architecture diagram"
      >
        {svg ? (
          <div
            className={cn(fit ? "[&_svg]:h-auto [&_svg]:w-full" : "w-max")}
            dangerouslySetInnerHTML={{ __html: svg }}
          />
        ) : (
          <p className="font-mono text-xs text-muted-foreground">Drawing diagram…</p>
        )}
      </div>
      {svg && (
        <figcaption className="mt-2 flex justify-end gap-1">
          <Button variant="ghost" size="sm" onClick={() => setFit((v) => !v)} aria-pressed={!fit}>
            {fit ? <ScreenFullIcon /> : <ScreenNormalIcon />} {fit ? "Actual size" : "Fit to width"}
          </Button>
          <Button variant="ghost" size="sm" onClick={download}>
            <DownloadIcon /> Download as SVG
          </Button>
        </figcaption>
      )}
    </figure>
  );
}
