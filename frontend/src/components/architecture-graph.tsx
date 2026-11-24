"use client";

import { useEffect, useId, useRef, useState } from "react";
import * as d3 from "d3";
import { DownloadIcon, ScreenNormalIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import type { ArchitectureEdge, ArchitectureNode, ModuleType } from "@/lib/api";

interface ArchitectureGraphProps {
  nodes: ArchitectureNode[];
  edges: ArchitectureEdge[];
  repo_full_name: string;
  total_symbols: number;
  total_modules?: number;
}

type SimNode = ArchitectureNode & d3.SimulationNodeDatum;
type SimLink = Omit<ArchitectureEdge, "source" | "target"> & d3.SimulationLinkDatum<SimNode> & { curved: boolean };

const TYPE_COLOR: Record<ModuleType, string> = {
  entry: "#f97316",
  core: "#22d3ee",
  storage: "#6366f1",
  utility: "#6b7280",
};
const TYPE_LABEL: Record<ModuleType, string> = { entry: "Entry point", core: "Core", storage: "Storage", utility: "Utility" };
const HEIGHT = 600;
const MONO = '"Monaspace Neon", ui-monospace, monospace';

export function ArchitectureGraph({ nodes, edges, repo_full_name, total_symbols, total_modules }: ArchitectureGraphProps) {
  const wrapper = useRef<HTMLDivElement>(null);
  const svgRef = useRef<SVGSVGElement>(null);
  const simulationRef = useRef<d3.Simulation<SimNode, SimLink> | null>(null);
  const fitRef = useRef<() => void>(() => undefined);
  const [hover, setHover] = useState<{ node: ArchitectureNode; x: number; y: number } | null>(null);
  // Several graphs can live in one chat; each needs its own marker id.
  const markerId = `arrow-${useId().replace(/[^a-zA-Z0-9]/g, "")}`;

  useEffect(() => {
    const container = wrapper.current;
    const svgElement = svgRef.current;
    if (!container || !svgElement) return;

    // D3 mutates the objects it simulates, so it works on copies of the props.
    const simNodes: SimNode[] = nodes.map((n) => ({ ...n }));
    const pairs = new Set(edges.map((e) => `${e.source}->${e.target}`));
    const simLinks: SimLink[] = edges.map((e) => ({ ...e, curved: pairs.has(`${e.target}->${e.source}`) }));

    const counts = nodes.map((n) => n.symbol_count);
    const minCount = Math.min(...counts);
    const maxCount = Math.max(...counts);
    const nodeRadius = (d: ArchitectureNode) => {
      const min = 20;
      const max = 45;
      if (maxCount === minCount) return (min + max) / 2;
      return min + ((d.symbol_count - minCount) / (maxCount - minCount)) * (max - min);
    };
    const importCounts = edges.filter((e) => e.type === "import").map((e) => e.count);
    const maxImport = Math.max(1, ...importCounts);
    const importWidth = (count: number) => (maxImport === 1 ? 1.5 : 1 + ((count - 1) / (maxImport - 1)) * 3);

    let width = container.clientWidth;
    const svg = d3.select(svgElement);
    svg.selectAll("*").remove();
    svg.attr("width", width).attr("height", HEIGHT).attr("viewBox", `0 0 ${width} ${HEIGHT}`);

    // A painted background, so a downloaded SVG is not transparent.
    const background = svg.append("rect").attr("width", width).attr("height", HEIGHT).attr("fill", "#0b0b0b");

    svg
      .append("defs")
      .append("marker")
      .attr("id", markerId)
      .attr("viewBox", "0 -5 10 10")
      .attr("refX", 10)
      .attr("refY", 0)
      .attr("orient", "auto")
      .attr("markerUnits", "userSpaceOnUse")
      .attr("markerWidth", 8)
      .attr("markerHeight", 8)
      .append("path")
      .attr("d", "M 0,-5 L 10,0 L 0,5")
      .attr("fill", "#475569");

    // Everything that pans and zooms lives in this one group; the legend does not.
    const g = svg.append("g");
    const zoom = d3
      .zoom<SVGSVGElement, unknown>()
      .scaleExtent([0.3, 3])
      .on("zoom", (event: d3.D3ZoomEvent<SVGSVGElement, unknown>) => g.attr("transform", event.transform.toString()));
    svg.call(zoom);

    const labelOf = new Map(nodes.map((n) => [n.id, n.label]));
    const link = g
      .append("g")
      .selectAll<SVGPathElement, SimLink>("path")
      .data(simLinks)
      .join("path")
      .attr("fill", "none")
      .attr("stroke", (d) => (d.type === "import" ? "#475569" : "#94a3b8"))
      .attr("stroke-opacity", (d) => (d.type === "import" ? 0.6 : 0.4))
      .attr("stroke-width", (d) => (d.type === "import" ? importWidth(d.count) : 1))
      .attr("stroke-dasharray", (d) => (d.type === "call" ? "5,4" : null))
      .attr("marker-end", (d) => (d.type === "import" ? `url(#${markerId})` : null));
    link.append("title").text((d) => {
      const source = typeof d.source === "object" ? d.source.id : String(d.source);
      const target = typeof d.target === "object" ? d.target.id : String(d.target);
      return `${labelOf.get(source)} ${d.type === "import" ? "imports" : "calls"} ${labelOf.get(target)} (${d.count})`;
    });

    const simulation = d3
      .forceSimulation<SimNode>(simNodes)
      .force("link", d3.forceLink<SimNode, SimLink>(simLinks).id((d) => d.id).distance(120).strength(0.8))
      .force("charge", d3.forceManyBody().strength(-400))
      .force("center", d3.forceCenter(width / 2, HEIGHT / 2))
      .force("collision", d3.forceCollide<SimNode>().radius((d) => nodeRadius(d) + 20))
      // forceCenter only moves the mean; weak gravity keeps modules with no edges from drifting off.
      .force("x", d3.forceX<SimNode>(width / 2).strength(0.05))
      .force("y", d3.forceY<SimNode>(HEIGHT / 2).strength(0.05));
    simulationRef.current = simulation;

    const drag = d3
      .drag<SVGGElement, SimNode>()
      .on("start", (event, d) => {
        if (!event.active) simulation.alphaTarget(0.3).restart();
        d.fx = d.x;
        d.fy = d.y;
      })
      .on("drag", (event, d) => {
        d.fx = event.x;
        d.fy = event.y;
      })
      .on("end", (event, d) => {
        if (!event.active) simulation.alphaTarget(0);
        d.fx = null;
        d.fy = null;
      });

    const node = g
      .append("g")
      .selectAll<SVGGElement, SimNode>("g")
      .data(simNodes)
      .join("g")
      .attr("cursor", "grab")
      .attr("data-node", (d) => d.id)
      .call(drag)
      .on("mouseenter mousemove", (event: MouseEvent, d) => {
        const [x, y] = d3.pointer(event, container);
        setHover({ node: d, x, y });
      })
      .on("mouseleave", () => setHover(null));

    node
      .append("circle")
      .attr("r", nodeRadius)
      .attr("fill", (d) => TYPE_COLOR[d.module_type])
      .attr("fill-opacity", 0.9)
      .attr("stroke", "#0b0b0b")
      .attr("stroke-width", 2);
    node
      .append("text")
      .attr("text-anchor", "middle")
      .attr("dy", (d) => nodeRadius(d) + 14)
      .attr("fill", "#e2e8f0")
      .attr("font-size", "11px")
      .attr("font-weight", "600")
      .attr("font-family", MONO)
      .text((d) => d.label);
    node
      .append("text")
      .attr("text-anchor", "middle")
      .attr("dy", (d) => nodeRadius(d) + 27)
      .attr("fill", "#64748b")
      .attr("font-size", "10px")
      .attr("font-family", MONO)
      .text((d) => `${d.symbol_count} symbols`);

    // Edges end at the target's rim (where the arrowhead sits), not its centre; mutual pairs bow apart.
    const edgePath = (d: SimLink) => {
      const s = d.source as SimNode;
      const t = d.target as SimNode;
      const dx = (t.x ?? 0) - (s.x ?? 0);
      const dy = (t.y ?? 0) - (s.y ?? 0);
      const dist = Math.hypot(dx, dy) || 1;
      const ux = dx / dist;
      const uy = dy / dist;
      const x1 = (s.x ?? 0) + ux * nodeRadius(s);
      const y1 = (s.y ?? 0) + uy * nodeRadius(s);
      const x2 = (t.x ?? 0) - ux * (nodeRadius(t) + 2);
      const y2 = (t.y ?? 0) - uy * (nodeRadius(t) + 2);
      if (!d.curved) return `M${x1},${y1}L${x2},${y2}`;
      return `M${x1},${y1}Q${(x1 + x2) / 2 - uy * 28},${(y1 + y2) / 2 + ux * 28} ${x2},${y2}`;
    };
    simulation.on("tick", () => {
      link.attr("d", edgePath);
      node.attr("transform", (d) => `translate(${d.x ?? 0},${d.y ?? 0})`);
    });

    const fit = () => {
      const pad = 40;
      const xs = simNodes.flatMap((d) => [(d.x ?? 0) - nodeRadius(d), (d.x ?? 0) + nodeRadius(d)]);
      const ys = simNodes.flatMap((d) => [(d.y ?? 0) - nodeRadius(d), (d.y ?? 0) + nodeRadius(d) + 32]);
      const [minX, maxX] = [Math.min(...xs), Math.max(...xs)];
      const [minY, maxY] = [Math.min(...ys), Math.max(...ys)];
      const scale = Math.max(0.3, Math.min(1.4, (width - pad * 2) / (maxX - minX || 1), (HEIGHT - pad * 2 - 40) / (maxY - minY || 1)));
      const transform = d3.zoomIdentity
        .translate(width / 2 - (scale * (minX + maxX)) / 2, (HEIGHT - 40) / 2 - (scale * (minY + maxY)) / 2)
        .scale(scale);
      svg.transition().duration(450).call(zoom.transform, transform);
    };
    fitRef.current = fit;
    let fitted = false;
    simulation.on("end", () => {
      if (!fitted) {
        fitted = true;
        fit();
      }
    });

    // Fixed legend, outside the zoom group so it never pans.
    const legend = svg.append("g").attr("font-family", MONO).attr("font-size", "11px");
    const legendBox = legend.append("rect").attr("height", 46).attr("rx", 6).attr("fill", "#000").attr("fill-opacity", 0.75).attr("stroke", "#242424");
    let legendX = 12;
    (Object.keys(TYPE_COLOR) as ModuleType[]).forEach((type) => {
      const item = legend.append("g").attr("transform", `translate(${legendX}, 16)`);
      item.append("circle").attr("r", 5).attr("fill", TYPE_COLOR[type]);
      item.append("text").attr("x", 10).attr("dy", "0.35em").attr("fill", "#cbd5e1").text(TYPE_LABEL[type]);
      // Monospace: ~6.7px per character at 11px, plus the dot and a gap.
      legendX += 10 + TYPE_LABEL[type].length * 6.7 + 16;
    });
    legendBox.attr("width", legendX - 4);
    const lines = legend.append("g").attr("transform", "translate(12, 34)");
    lines.append("line").attr("x2", 26).attr("stroke", "#475569").attr("stroke-width", 2);
    lines.append("text").attr("x", 32).attr("dy", "0.35em").attr("fill", "#cbd5e1").text("imports");
    lines.append("line").attr("x1", 100).attr("x2", 126).attr("stroke", "#94a3b8").attr("stroke-dasharray", "5,4");
    lines.append("text").attr("x", 132).attr("dy", "0.35em").attr("fill", "#cbd5e1").text("calls");
    const placeLegend = () => legend.attr("transform", `translate(12, ${HEIGHT - 58})`);
    placeLegend();

    const observer = new ResizeObserver(() => {
      const next = container.clientWidth;
      if (!next || next === width) return;
      width = next;
      svg.attr("width", width).attr("viewBox", `0 0 ${width} ${HEIGHT}`);
      background.attr("width", width);
      simulation.force("center", d3.forceCenter(width / 2, HEIGHT / 2));
      simulation.force("x", d3.forceX<SimNode>(width / 2).strength(0.05));
      fitted = false;
      simulation.alpha(0.3).restart();
    });
    observer.observe(container);

    return () => {
      observer.disconnect();
      simulation.stop();
      svg.on(".zoom", null);
      svg.selectAll("*").remove();
    };
  }, [nodes, edges, markerId]);

  function download() {
    const svgElement = svgRef.current;
    if (!svgElement) return;
    simulationRef.current?.stop();
    const markup = new XMLSerializer().serializeToString(svgElement);
    const url = URL.createObjectURL(new Blob([markup], { type: "image/svg+xml" }));
    const link = Object.assign(document.createElement("a"), {
      href: url,
      download: `${repo_full_name.split("/").pop()}-architecture.svg`,
    });
    link.click();
    URL.revokeObjectURL(url);
  }

  const tooltipWidth = 280;
  const containerWidth = wrapper.current?.clientWidth ?? 0;

  return (
    <figure className="my-4">
      <div
        ref={wrapper}
        className="relative overflow-hidden rounded-lg border border-border bg-surface"
        style={{ height: HEIGHT, minHeight: 500 }}
        aria-label={`Architecture graph of ${repo_full_name}`}
      >
        <svg ref={svgRef} role="img" className="block touch-none" />
        {hover && (
          <div
            className="pointer-events-none absolute z-10 max-h-72 overflow-hidden rounded-lg border border-border bg-popover p-3 shadow-xl"
            style={{
              width: tooltipWidth,
              left: Math.min(hover.x + 16, Math.max(8, containerWidth - tooltipWidth - 8)),
              top: Math.min(hover.y + 16, HEIGHT - 120),
            }}
          >
            <p className="font-mono text-sm font-semibold text-white">{hover.node.label}</p>
            <p className="mt-1 flex items-center gap-2 text-xs text-muted-foreground">
              <span
                className="rounded-full px-2 py-0.5 text-[0.7rem] font-medium text-black"
                style={{ background: TYPE_COLOR[hover.node.module_type] }}
              >
                {TYPE_LABEL[hover.node.module_type]}
              </span>
              {hover.node.symbol_count} symbols · {hover.node.files.length} file{hover.node.files.length === 1 ? "" : "s"}
            </p>
            <ul className="mt-2 space-y-0.5 font-mono text-[0.7rem] text-muted-foreground">
              {hover.node.files.slice(0, 14).map((file) => (
                <li key={file} className="truncate">{file}</li>
              ))}
              {hover.node.files.length > 14 && <li className="text-faint">+{hover.node.files.length - 14} more</li>}
            </ul>
          </div>
        )}
      </div>
      <figcaption className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <span className="font-mono text-xs text-faint">
          {nodes.length}
          {total_modules && total_modules > nodes.length ? ` of ${total_modules}` : ""} modules · {total_symbols} symbols ·
          drag nodes, scroll to zoom
        </span>
        <span className="flex gap-1">
          <Button variant="ghost" size="sm" onClick={() => fitRef.current()}>
            <ScreenNormalIcon /> Reset view
          </Button>
          <Button variant="ghost" size="sm" onClick={download}>
            <DownloadIcon /> Download SVG
          </Button>
        </span>
      </figcaption>
    </figure>
  );
}
