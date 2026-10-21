"use client";

import Link from "next/link";
import { MarkGithubIcon } from "@primer/octicons-react";
import { Logo } from "@/components/Logo";
import { Button } from "@/components/ui/button";
import { REPO_URL } from "@/lib/constants";
import { scrollToSection } from "./SmoothScroll";

const LINKS = [
  { href: "#features", label: "Features" },
  { href: "#architecture", label: "Architecture" },
  { href: "#install", label: "Install" },
  { href: "#api", label: "API" },
];

export function Nav() {
  return (
    <header className="fixed inset-x-0 top-0 z-50 border-b border-border/60 bg-black/70 backdrop-blur-md">
      <nav className="mx-auto flex h-14 max-w-6xl items-center justify-between px-4 sm:px-6">
        <Link href="/" aria-label="NEXUS home">
          <Logo />
        </Link>
        <div className="hidden items-center gap-6 text-sm text-muted-foreground md:flex">
          {LINKS.map((link) => (
            <a
              key={link.href}
              href={link.href}
              onClick={(e) => {
                e.preventDefault();
                scrollToSection(link.href);
              }}
              className="transition-colors hover:text-foreground"
            >
              {link.label}
            </a>
          ))}
        </div>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="icon" asChild>
            <a href={REPO_URL} target="_blank" rel="noreferrer" aria-label="NEXUS on GitHub">
              <MarkGithubIcon size={18} />
            </a>
          </Button>
          <Button asChild size="sm">
            <Link href="/app">Open app</Link>
          </Button>
        </div>
      </nav>
    </header>
  );
}
