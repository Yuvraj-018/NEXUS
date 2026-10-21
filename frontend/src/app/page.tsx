import Link from "next/link";
import { MarkGithubIcon } from "@primer/octicons-react";
import { Logo } from "@/components/Logo";
import { Architecture } from "@/components/landing/Architecture";
import { Features } from "@/components/landing/Features";
import { Hero } from "@/components/landing/Hero";
import { ApiReference, InstallGuide } from "@/components/landing/InstallGuide";
import { Nav } from "@/components/landing/Nav";
import { SmoothScroll } from "@/components/landing/SmoothScroll";
import { REPO_URL } from "@/lib/constants";

export default function LandingPage() {
  return (
    <>
      <Nav />
      <SmoothScroll>
        <main>
          <Hero />
          <Features />
          <Architecture />
          <InstallGuide />
          <ApiReference />
        </main>
        <footer className="border-t border-border">
          <div className="mx-auto flex max-w-6xl flex-col gap-4 px-4 py-10 text-sm text-muted-foreground sm:flex-row sm:items-center sm:justify-between sm:px-6">
            <div className="flex items-center gap-3">
              <Logo className="text-foreground" />
              <span>FastAPI · LangGraph · tree-sitter · ChromaDB · Ollama · Groq</span>
            </div>
            <div className="flex items-center gap-5">
              <Link href="/app" className="hover:text-foreground">
                Open app
              </Link>
              <a href={REPO_URL} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 hover:text-foreground">
                <MarkGithubIcon size={16} /> Source
              </a>
            </div>
          </div>
        </footer>
      </SmoothScroll>
    </>
  );
}
