import type { HighlighterCore, ShikiTransformer } from "shiki/core";

// Fine-grained Shiki with the JavaScript regex engine: the default bundle loads Oniguruma WebAssembly via
// top-level await, which breaks client components under Next 14 and ships every grammar to the browser.
const LANGS = ["python", "javascript", "typescript", "tsx", "go", "java", "bash", "json", "yaml", "diff"] as const;
export const THEME = "github-dark-default";

let highlighter: Promise<HighlighterCore> | null = null;

function getHighlighter(): Promise<HighlighterCore> {
  highlighter ??= (async () => {
    const [{ createHighlighterCore }, { createJavaScriptRegexEngine }] = await Promise.all([
      import("shiki/core"),
      import("shiki/engine/javascript"),
    ]);
    return createHighlighterCore({
      themes: [import("@shikijs/themes/github-dark-default")],
      langs: [
        import("@shikijs/langs/python"),
        import("@shikijs/langs/javascript"),
        import("@shikijs/langs/typescript"),
        import("@shikijs/langs/tsx"),
        import("@shikijs/langs/go"),
        import("@shikijs/langs/java"),
        import("@shikijs/langs/bash"),
        import("@shikijs/langs/json"),
        import("@shikijs/langs/yaml"),
        import("@shikijs/langs/diff"),
      ],
      engine: createJavaScriptRegexEngine(),
    });
  })();
  return highlighter;
}

function resolveLang(lang: string | undefined): string {
  const normalised = (lang ?? "").toLowerCase();
  const alias: Record<string, string> = { py: "python", js: "javascript", ts: "typescript", sh: "bash", shell: "bash" };
  const resolved = alias[normalised] ?? normalised;
  return (LANGS as readonly string[]).includes(resolved) ? resolved : "text";
}

function markLines(start: number, end: number): ShikiTransformer {
  return {
    line(node, line) {
      if (line >= start && line <= end) this.addClassToHast(node, "cited");
    },
  };
}

export async function highlight(code: string, lang?: string, cited?: { start: number; end: number }): Promise<string> {
  const h = await getHighlighter();
  return h.codeToHtml(code, {
    lang: resolveLang(lang),
    theme: THEME,
    transformers: cited ? [markLines(cited.start, cited.end)] : [],
  });
}
