"use client";

import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { MarkGithubIcon } from "@primer/octicons-react";
import { Logo } from "@/components/Logo";
import { Button } from "@/components/ui/button";
import { getCurrentUser, signInUrl } from "@/lib/auth";

const ERRORS: Record<string, string> = {
  access_denied: "Sign-in was cancelled on GitHub.",
  github_error: "GitHub couldn't complete the sign-in. Please try again.",
  not_configured: "Sign-in isn't configured yet: set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET on the backend.",
};

function LoginForm() {
  const router = useRouter();
  const error = useSearchParams().get("error");
  const [checking, setChecking] = useState(true);

  useEffect(() => {
    getCurrentUser().then((user) => {
      if (user) router.replace("/app");
      else setChecking(false);
    });
  }, [router]);

  return (
    <div className="w-full max-w-sm">
      <Link href="/" aria-label="NEXUS home">
        <Logo className="text-lg" />
      </Link>
      <h1 className="mt-10 text-3xl font-semibold tracking-tight text-white">Sign in to NEXUS</h1>
      <p className="mt-3 leading-relaxed text-muted-foreground">
        NEXUS answers from the repositories your GitHub account can read, and nothing else.
      </p>
      {error && (
        <p role="alert" className="mt-6 rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {ERRORS[error] ?? "Sign-in failed. Please try again."}
        </p>
      )}
      <Button asChild size="lg" className="mt-8 h-11 w-full text-[0.95rem]">
        <a href={signInUrl} aria-busy={checking}>
          <MarkGithubIcon size={18} /> Sign in with GitHub
        </a>
      </Button>
      <p className="mt-6 text-xs leading-relaxed text-faint">
        Access to each repository is checked with GitHub on your behalf. Your GitHub token stays on the server.
      </p>
    </div>
  );
}

export default function LoginPage() {
  return (
    <main className="flex min-h-svh items-center justify-center px-4">
      <Suspense>
        <LoginForm />
      </Suspense>
    </main>
  );
}
