"use client";

import { memo, useEffect, useState } from "react";
import ReactMarkdown, { defaultUrlTransform, type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { FileCodeIcon } from "@primer/octicons-react";
import { MermaidDiagram } from "@/components/mermaid-diagram";
import { highlight } from "@/lib/highlight";

export interface CitationTarget {
  path: string;
  start: number;
  end: number;
}

// Same shape the backend validates: [path:start-end], not already followed by a link target.
const CITATION = /\[([^\[\]\s`]+?):(\d+)-(\d+)\](?!\()/g;

function linkCitations(markdown: string): string {
  return markdown.replace(CITATION, (_, path, start, end) => `[${path}:${start}-${end}](cite:${path}:${start}:${end})`);
}

function parseCite(href: string): CitationTarget | null {
  const match = /^cite:(.+):(\d+):(\d+)$/.exec(href);
  return match ? { path: match[1], start: Number(match[2]), end: Number(match[3]) } : null;
}

function CodeBlock({ code, lang }: { code: string; lang?: string }) {
  const [html, setHtml] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    highlight(code, lang).then((result) => !cancelled && setHtml(result));
    return () => {
      cancelled = true;
    };
  }, [code, lang]);
  return (
    <div className="my-4 overflow-hidden rounded-lg border border-border bg-surface">
      {lang && <div className="border-b border-border px-3 py-1 font-mono text-[0.7rem] text-muted-foreground">{lang}</div>}
      {html ? (
        <div className="overflow-x-auto px-4 py-3" dangerouslySetInnerHTML={{ __html: html }} />
      ) : (
        <pre className="shiki overflow-x-auto px-4 py-3">
          <code>{code}</code>
        </pre>
      )}
    </div>
  );
}

interface AnswerMarkdownProps {
  text: string;
  onCite: (target: CitationTarget) => void;
  streaming?: boolean;
  /** File name (without extension) for a downloaded diagram. */
  diagramName?: string;
}

function AnswerMarkdownBase({ text, onCite, streaming = false, diagramName }: AnswerMarkdownProps) {
  const components: Components = {
    pre: ({ children }) => <>{children}</>,
    code: ({ className, children }) => {
      const lang = /language-(\w+)/.exec(className ?? "")?.[1];
      const content = String(children ?? "");
      if (!lang && !content.includes("\n")) return <code>{children}</code>;
      if (lang === "mermaid") {
        // Diagrams are always rendered, never shown as syntax; a half-streamed one waits for the end.
        return streaming ? (
          <p className="my-4 font-mono text-xs text-muted-foreground">Drawing diagram…</p>
        ) : (
          <MermaidDiagram code={content.replace(/\n$/, "")} filename={diagramName} />
        );
      }
      return <CodeBlock code={content.replace(/\n$/, "")} lang={lang} />;
    },
    a: ({ href, children }) => {
      const cite = href ? parseCite(href) : null;
      if (cite) {
        return (
          <button
            type="button"
            onClick={() => onCite(cite)}
            className="mx-0.5 inline-flex items-center gap-1 rounded border border-orange/40 bg-orange-soft px-1.5 py-px align-baseline font-mono text-[0.75rem] text-orange transition-colors hover:border-orange hover:bg-orange/20"
            title={`Open ${cite.path} at lines ${cite.start}-${cite.end}`}
          >
            <FileCodeIcon size={12} />
            {cite.path.split("/").pop()}:{cite.start}-{cite.end}
          </button>
        );
      }
      return (
        <a href={href} target="_blank" rel="noreferrer" className="text-orange underline-offset-4 hover:underline">
          {children}
        </a>
      );
    },
  };

  return (
    <div className="answer text-[0.95rem] text-foreground">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={components}
        urlTransform={(url) => (url.startsWith("cite:") ? url : defaultUrlTransform(url))}
      >
        {linkCitations(text)}
      </ReactMarkdown>
    </div>
  );
}

export const AnswerMarkdown = memo(AnswerMarkdownBase);
