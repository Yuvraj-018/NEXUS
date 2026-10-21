"use client";

import { useRef, useState } from "react";
import { gsap } from "gsap";
import { useGSAP } from "@gsap/react";
import { DrawSVGPlugin } from "gsap/DrawSVGPlugin";
import { MotionPathPlugin } from "gsap/MotionPathPlugin";
import { ScrollTrigger } from "gsap/ScrollTrigger";
import { cn } from "@/lib/utils";
import { useSmootherReady } from "./SmoothScroll";

gsap.registerPlugin(DrawSVGPlugin, MotionPathPlugin, ScrollTrigger);

type Pt = { x: number; y: number };
type Layout = "d" | "m";

interface NodeDef {
  id: string;
  label: string;
  sub: string;
  store?: boolean;
  d: Pt;
  m: Pt;
}

interface EdgeDef {
  id: string;
  from: string;
  to: string;
  kind: "flow" | "data" | "loop" | "return";
  // Explicit routes where the automatic straight/elbow path would cross a node; null hides the edge.
  path?: Partial<Record<Layout, string | null>>;
}

interface Step {
  node: string;
  edges: string[];
  title: string;
  text: string;
}

const DIMENSIONS = {
  d: { w: 1180, h: 520, nw: 150, nh: 56 },
  m: { w: 360, h: 1050, nw: 150, nh: 50 },
} as const;

const NODES: NodeDef[] = [
  { id: "push", label: "GitHub push", sub: "default branch", d: { x: 105, y: 70 }, m: { x: 95, y: 40 } },
  { id: "webhook", label: "Webhook", sub: "HMAC-SHA256", d: { x: 295, y: 70 }, m: { x: 95, y: 125 } },
  { id: "celery", label: "Celery worker", sub: "Redis queue", d: { x: 485, y: 70 }, m: { x: 95, y: 210 } },
  { id: "treesitter", label: "tree-sitter", sub: "AST chunks", d: { x: 675, y: 70 }, m: { x: 95, y: 295 } },
  { id: "embed", label: "nomic-embed-text", sub: "changed chunks", d: { x: 865, y: 70 }, m: { x: 95, y: 380 } },
  { id: "sqlite", label: "SQLite graph", sub: "calls · imports", store: true, d: { x: 675, y: 250 }, m: { x: 265, y: 295 } },
  { id: "chroma", label: "ChromaDB", sub: "768-d vectors", store: true, d: { x: 865, y: 250 }, m: { x: 265, y: 380 } },
  { id: "question", label: "Question", sub: "web · @codeagent", d: { x: 1060, y: 250 }, m: { x: 95, y: 500 } },
  { id: "router", label: "Intent router", sub: "lookup · flow · arch", d: { x: 1060, y: 430 }, m: { x: 95, y: 585 } },
  { id: "retrieval", label: "Retrieval", sub: "symbol + semantic", d: { x: 865, y: 430 }, m: { x: 265, y: 670 } },
  { id: "traversal", label: "Graph traversal", sub: "callers · callees", d: { x: 675, y: 430 }, m: { x: 265, y: 755 } },
  { id: "reflection", label: "Reflection", sub: "anything missing?", d: { x: 485, y: 430 }, m: { x: 95, y: 840 } },
  { id: "synth", label: "Synthesizer", sub: "Groq · streamed", d: { x: 295, y: 430 }, m: { x: 95, y: 925 } },
  { id: "answer", label: "Cited answer", sub: "file:line receipts", d: { x: 105, y: 430 }, m: { x: 95, y: 1010 } },
];

const EDGES: EdgeDef[] = [
  { id: "e1", from: "push", to: "webhook", kind: "flow" },
  { id: "e2", from: "webhook", to: "celery", kind: "flow" },
  { id: "e3", from: "celery", to: "treesitter", kind: "flow" },
  { id: "e4", from: "treesitter", to: "embed", kind: "flow" },
  { id: "e5", from: "treesitter", to: "sqlite", kind: "flow" },
  { id: "e6", from: "embed", to: "chroma", kind: "flow" },
  { id: "e7", from: "question", to: "router", kind: "flow" },
  { id: "e8", from: "router", to: "retrieval", kind: "flow" },
  { id: "e9", from: "chroma", to: "retrieval", kind: "data" },
  { id: "e10", from: "retrieval", to: "traversal", kind: "flow" },
  { id: "e11", from: "sqlite", to: "traversal", kind: "data", path: { m: "M340 295 H353 V755 H342" } },
  { id: "e12", from: "traversal", to: "reflection", kind: "flow" },
  { id: "e13", from: "reflection", to: "retrieval", kind: "loop", path: { d: "M485 458 V494 H865 V460", m: "M20 840 H8 V670 H188" } },
  { id: "e14", from: "reflection", to: "synth", kind: "flow" },
  { id: "e15", from: "synth", to: "answer", kind: "flow" },
  { id: "e16", from: "answer", to: "push", kind: "return", path: { m: null } },
];

const STEPS: Step[] = [
  { node: "push", edges: [], title: "A push lands", text: "GitHub sends a push event for the default branch to the App's webhook." },
  { node: "webhook", edges: ["e1"], title: "Verified in milliseconds", text: "The HMAC-SHA256 signature is checked, a job row is written, and GitHub gets its 200 before any heavy work starts." },
  { node: "celery", edges: ["e2"], title: "Queued, not blocking", text: "A Celery worker takes the job from Redis. A per-repo lock means a burst of pushes never interleaves." },
  { node: "treesitter", edges: ["e3"], title: "Parsed, not split", text: "tree-sitter walks the syntax tree: every function, class and method becomes one chunk with its docstring, imports and calls." },
  { node: "sqlite", edges: ["e5"], title: "Who calls what", text: "Symbols and call edges go into a per-repo SQLite graph, and a second pass resolves each call to the function it reaches." },
  { node: "embed", edges: ["e4"], title: "Embedded where it changed", text: "nomic-embed-text runs locally in Ollama. Chunks whose content hash is unchanged are skipped." },
  { node: "chroma", edges: ["e6"], title: "Stored for search", text: "Vectors and metadata are upserted into ChromaDB, and chunks from deleted files are removed." },
  { node: "question", edges: [], title: "Someone asks", text: "A question arrives from the web chat or from an @codeagent mention on GitHub." },
  { node: "router", edges: ["e7"], title: "What kind of question?", text: "The router classifies it as a direct lookup, a multi-hop flow or an architectural survey, and plans the searches." },
  { node: "retrieval", edges: ["e8", "e9"], title: "Find the code", text: "Named symbols are fetched by metadata and everything else by semantic search, with test files ranked down." },
  { node: "traversal", edges: ["e10", "e11"], title: "Follow the calls", text: "For flows, the call graph adds what the retrieved code calls and who calls it, ranked by the hit that led there." },
  { node: "reflection", edges: ["e12", "e13"], title: "Anything missing?", text: "A reflection pass looks for gaps and loops back to retrieval with targeted queries, at most three times." },
  { node: "synth", edges: ["e14"], title: "Write it up", text: "Groq streams the answer, and every claim must cite the file and line range of code it was shown." },
  { node: "answer", edges: ["e15", "e16"], title: "Receipts included", text: "Citations are checked against the retrieved code, then the answer lands in the chat or as a reply on GitHub." },
];

const INDEX_LOOP = ["e1", "e2", "e3", "e4", "e6"];
const QUERY_LOOP = ["e7", "e8", "e10", "e12", "e14", "e15"];
const ORANGE = "#f55036";
const NODE_BY_ID = Object.fromEntries(NODES.map((n) => [n.id, n]));
const STEP_OF_NODE = Object.fromEntries(STEPS.map((s, i) => [s.node, i + 1]));

function autoPath(a: Pt, b: Pt, layout: Layout): string {
  const { nw, nh } = DIMENSIONS[layout];
  const gap = 2;
  if (a.y === b.y) {
    const dir = Math.sign(b.x - a.x);
    return `M${a.x + dir * (nw / 2)} ${a.y} H${b.x - dir * (nw / 2 + gap)}`;
  }
  if (a.x === b.x) {
    const dir = Math.sign(b.y - a.y);
    return `M${a.x} ${a.y + dir * (nh / 2)} V${b.y - dir * (nh / 2 + gap)}`;
  }
  const dx = Math.sign(b.x - a.x);
  const dy = Math.sign(b.y - a.y);
  return `M${a.x + dx * (nw / 2)} ${a.y} H${b.x} V${b.y - dy * (nh / 2 + gap)}`;
}

function edgePath(edge: EdgeDef, layout: Layout): string | null {
  if (edge.path && layout in edge.path) return edge.path[layout] ?? null;
  return autoPath(NODE_BY_ID[edge.from][layout], NODE_BY_ID[edge.to][layout], layout);
}

function Diagram({ layout, className }: { layout: Layout; className?: string }) {
  const { w, h, nw, nh } = DIMENSIONS[layout];
  return (
    <svg
      data-layout={layout}
      viewBox={`0 0 ${w} ${h}`}
      className={cn("h-auto w-full overflow-visible", className)}
      role="img"
      aria-label="NEXUS architecture: indexing pipeline and query agent"
    >
      <defs>
        <marker id={`arrow-${layout}`} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
          <path d="M0 0 L8 4 L0 8 z" fill="#3a3a3a" />
        </marker>
      </defs>
      {layout === "d" && (
        <g className="fill-faint font-mono text-[12px]">
          <text x="30" y="22">indexing pipeline · on every push</text>
          <text x="1150" y="512" textAnchor="end">query agent · LangGraph</text>
        </g>
      )}
      {EDGES.map((edge) => {
        const d = edgePath(edge, layout);
        if (!d) return null;
        const dashed = edge.kind === "data" || edge.kind === "return";
        return (
          <g key={edge.id}>
            <path d={d} fill="none" stroke="#2c2c2c" strokeWidth={1.5} strokeDasharray={dashed ? "4 5" : undefined} markerEnd={`url(#arrow-${layout})`} />
            <path
              data-edge={edge.id}
              data-kind={edge.kind}
              d={d}
              fill="none"
              stroke={ORANGE}
              strokeWidth={2}
              strokeDasharray={dashed ? "4 5" : undefined}
              opacity={0}
            />
          </g>
        );
      })}
      {NODES.map((node) => {
        const p = node[layout];
        return (
          <g key={node.id} data-node={node.id} transform={`translate(${p.x - nw / 2} ${p.y - nh / 2})`}>
            <rect width={nw} height={nh} rx={node.store ? 16 : 8} fill="#0b0b0b" stroke="#2c2c2c" strokeWidth={1.25} />
            <text x={9} y={14} className="fill-faint font-mono text-[9px]">
              {String(STEP_OF_NODE[node.id]).padStart(2, "0")}
            </text>
            <text x={nw / 2} y={nh / 2 - 3} textAnchor="middle" className="fill-foreground text-[13px] font-semibold">
              {node.label}
            </text>
            <text x={nw / 2} y={nh / 2 + 13} textAnchor="middle" className="fill-muted-foreground font-mono text-[10px]">
              {node.sub}
            </text>
          </g>
        );
      })}
      {EDGES.map((edge) => (
        <circle key={edge.id} data-packet={edge.id} r={4.5} fill={ORANGE} opacity={0} style={{ filter: "drop-shadow(0 0 6px #f55036)" }} />
      ))}
      <circle data-ambient="index" r={4} fill={ORANGE} opacity={0} style={{ filter: "drop-shadow(0 0 6px #f55036)" }} />
      <circle data-ambient="query" r={4} fill={ORANGE} opacity={0} style={{ filter: "drop-shadow(0 0 6px #f55036)" }} />
    </svg>
  );
}

function buildWalkthrough(svg: SVGSVGElement): gsap.core.Timeline {
  const q = gsap.utils.selector(svg);
  const tl = gsap.timeline({ defaults: { ease: "none" } });
  let previous: Element | null = null;
  STEPS.forEach((step, i) => {
    const label = `s${i}`;
    tl.addLabel(label);
    for (const edgeId of step.edges) {
      const overlay = svg.querySelector<SVGPathElement>(`[data-edge="${edgeId}"]`);
      if (!overlay) continue;
      if (overlay.dataset.kind === "flow" || overlay.dataset.kind === "loop") {
        tl.set(overlay, { opacity: 1 }, label).fromTo(overlay, { drawSVG: "0%" }, { drawSVG: "100%", duration: 1 }, label);
      } else {
        tl.fromTo(overlay, { opacity: 0 }, { opacity: 0.85, duration: 1 }, label);
      }
      const packet = q(`[data-packet="${edgeId}"]`)[0];
      tl.set(packet, { opacity: 1 }, label)
        .to(packet, { motionPath: { path: overlay, align: overlay, alignOrigin: [0.5, 0.5] }, duration: 1 }, label)
        .set(packet, { opacity: 0 }, `${label}+=1`);
    }
    const rect = q(`[data-node="${step.node}"] rect`)[0];
    const at = step.edges.length ? `${label}+=0.85` : label;
    tl.to(rect, { stroke: ORANGE, fill: "rgba(245,80,54,0.14)", duration: 0.3 }, at);
    if (previous) tl.to(previous, { fill: "rgba(245,80,54,0.05)", duration: 0.3 }, at);
    previous = rect;
  });
  tl.to({}, { duration: 0.8 });
  return tl;
}

function buildAmbient(svg: SVGSVGElement): gsap.core.Timeline {
  const q = gsap.utils.selector(svg);
  const tl = gsap.timeline({ paused: true, repeat: -1, repeatDelay: 0.3 });
  for (const [name, edges] of [["index", INDEX_LOOP], ["query", QUERY_LOOP]] as const) {
    const packet = q(`[data-ambient="${name}"]`)[0];
    const lane = gsap.timeline();
    lane.set(packet, { opacity: 1 });
    for (const edgeId of edges) {
      const path = svg.querySelector<SVGPathElement>(`[data-edge="${edgeId}"]`);
      if (!path) continue;
      lane.to(packet, { motionPath: { path, align: path, alignOrigin: [0.5, 0.5] }, duration: 0.55, ease: "power1.inOut" });
    }
    lane.set(packet, { opacity: 0 });
    tl.add(lane, 0);
  }
  return tl;
}

function revealAll(svg: SVGSVGElement) {
  const q = gsap.utils.selector(svg);
  gsap.set(q('[data-kind="flow"], [data-kind="loop"]'), { opacity: 1, drawSVG: "100%" });
  gsap.set(q('[data-kind="data"], [data-kind="return"]'), { opacity: 0.85 });
  gsap.set(q("[data-node] rect"), { stroke: ORANGE, fill: "rgba(245,80,54,0.05)" });
}

export function Architecture() {
  const section = useRef<HTMLElement>(null);
  const ready = useSmootherReady();
  const [active, setActive] = useState(0);

  useGSAP(
    () => {
      if (!ready || !section.current) return;
      const desktopSvg = section.current.querySelector<SVGSVGElement>('svg[data-layout="d"]')!;
      const mobileSvg = section.current.querySelector<SVGSVGElement>('svg[data-layout="m"]')!;
      const stepFromProgress = (tl: gsap.core.Timeline) => {
        const t = tl.time();
        let index = 0;
        STEPS.forEach((_, i) => {
          if (tl.labels[`s${i}`] <= t) index = i;
        });
        setActive(index);
      };

      const mm = gsap.matchMedia();
      mm.add(
        {
          desktop: "(min-width: 768px) and (prefers-reduced-motion: no-preference)",
          mobile: "(max-width: 767px) and (prefers-reduced-motion: no-preference)",
          reduce: "(prefers-reduced-motion: reduce)",
        },
        (context) => {
          const { desktop, mobile } = context.conditions ?? {};
          if (desktop) {
            const walkthrough = buildWalkthrough(desktopSvg);
            const ambient = buildAmbient(desktopSvg);
            ScrollTrigger.create({
              trigger: "[data-pin]",
              start: "top top",
              end: `+=${STEPS.length * 230}`,
              pin: true,
              scrub: 0.8,
              animation: walkthrough,
              onUpdate: () => stepFromProgress(walkthrough),
              onLeave: () => ambient.restart(),
              onEnterBack: () => {
                ambient.pause(0);
                gsap.set(desktopSvg.querySelectorAll("[data-ambient]"), { opacity: 0 });
              },
            });
          } else if (mobile) {
            const walkthrough = buildWalkthrough(mobileSvg);
            ScrollTrigger.create({
              trigger: mobileSvg,
              start: "top 70%",
              end: "bottom 55%",
              scrub: 0.6,
              animation: walkthrough,
              onUpdate: () => stepFromProgress(walkthrough),
            });
          } else {
            revealAll(desktopSvg);
            revealAll(mobileSvg);
            setActive(STEPS.length - 1);
          }
        },
      );
      return () => mm.revert();
    },
    { scope: section, dependencies: [ready] },
  );

  const step = STEPS[active];

  return (
    <section ref={section} id="architecture" className="border-y border-border bg-surface">
      <div data-pin className="mx-auto flex max-w-6xl flex-col justify-center px-4 py-16 sm:px-6 md:min-h-svh md:pt-20 md:pb-8">
        <div className="max-w-2xl">
          <p className="font-mono text-sm text-orange">How NEXUS works</p>
          <h2 className="mt-3 text-3xl font-semibold tracking-tight text-white sm:text-4xl">
            From a push to a cited answer
          </h2>
          <p className="mt-3 leading-relaxed text-muted-foreground">
            The top lane runs on every push and keeps the index current. The bottom lane runs for every question. Scroll
            to follow one of each through the system.
          </p>
        </div>

        <Diagram layout="d" className="mt-8 hidden max-h-[56svh] md:block" />
        <Diagram layout="m" className="mx-auto mt-10 max-w-sm md:hidden" />

        <div className="mt-6 hidden min-h-[96px] items-start gap-6 md:flex" aria-live="polite">
          <span className="font-mono text-sm text-orange tabular-nums">
            {String(active + 1).padStart(2, "0")} / {STEPS.length}
          </span>
          <div>
            <p className="font-semibold text-white">{step.title}</p>
            <p className="mt-1 max-w-2xl text-sm leading-relaxed text-muted-foreground">{step.text}</p>
          </div>
        </div>

        <ol className="mt-8 space-y-4 md:hidden">
          {STEPS.map((s, i) => (
            <li key={s.node} className={cn("flex gap-3 transition-opacity", i > active && "opacity-40")}>
              <span className={cn("font-mono text-xs tabular-nums", i <= active ? "text-orange" : "text-faint")}>
                {String(i + 1).padStart(2, "0")}
              </span>
              <div>
                <p className="text-sm font-semibold text-white">{s.title}</p>
                <p className="mt-0.5 text-sm leading-relaxed text-muted-foreground">{s.text}</p>
              </div>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}
