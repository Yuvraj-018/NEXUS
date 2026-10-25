"use client";

import { createContext, createElement, useContext, type ReactNode } from "react";
import { API_URL } from "@/lib/api-url";

export interface User {
  user_id: number;
  username: string;
  avatar_url: string;
}

/** Browser-side session check. The session cookie is HttpOnly, so the only way to know is to ask the API. */
export async function getCurrentUser(): Promise<User | null> {
  try {
    const res = await fetch(`${API_URL}/auth/me`, { credentials: "include" });
    if (!res.ok) return null;
    return (await res.json()) as User;
  } catch {
    return null;
  }
}

/**
 * Every call to the API goes through here so the session cookie is always sent. A 401 means the session
 * expired or was revoked (logout elsewhere, Redis key deleted), so the user is sent back to sign in.
 */
export async function authFetch(url: string, options: RequestInit = {}): Promise<Response> {
  const response = await fetch(url, {
    ...options,
    credentials: "include",
    // Content-Type only when there is a body: a JSON header on a GET turns it into a CORS preflight.
    headers: options.body ? { "Content-Type": "application/json", ...options.headers } : options.headers,
  });
  if (response.status === 401 && typeof window !== "undefined" && window.location.pathname !== "/login") {
    window.location.assign("/login");
  }
  return response;
}

export const signInUrl = `${API_URL}/auth/login`;
export const signOutUrl = `${API_URL}/auth/logout`;

const AuthContext = createContext<User | null>(null);

export function AuthProvider({ user, children }: { user: User; children: ReactNode }) {
  return createElement(AuthContext.Provider, { value: user }, children);
}

export function useAuth(): User {
  const user = useContext(AuthContext);
  if (!user) throw new Error("useAuth must be used inside the protected layout");
  return user;
}
