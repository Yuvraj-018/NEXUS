"use client";

import { Suspense, useEffect } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { LogoMark } from "@/components/Logo";
import { getCurrentUser } from "@/lib/auth";

// The backend finishes OAuth, sets the session cookie and lands the browser here. This page confirms the
// session took hold before entering the app, and turns sign-in errors into a message on /login.
function Callback() {
  const router = useRouter();
  const error = useSearchParams().get("error");

  useEffect(() => {
    if (error) {
      router.replace(`/login?error=${encodeURIComponent(error)}`);
      return;
    }
    getCurrentUser().then((user) => router.replace(user ? "/app" : "/login?error=github_error"));
  }, [error, router]);

  return (
    <p className="flex items-center gap-3 font-mono text-sm text-muted-foreground" aria-live="polite">
      <LogoMark className="animate-pulse" />
      Signing you in…
    </p>
  );
}

export default function AuthCallbackPage() {
  return (
    <main className="flex min-h-svh items-center justify-center px-4">
      <Suspense>
        <Callback />
      </Suspense>
    </main>
  );
}
