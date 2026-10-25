import { cookies } from "next/headers";
import type { User } from "@/lib/auth";
import { INTERNAL_API_URL } from "@/lib/api-url";

/**
 * Server-side session check for the protected layout. A server component's fetch has no browser cookie
 * jar, so the session cookie is forwarded explicitly. The cookie reaches this server because cookies are
 * scoped by host, not port: the one set by localhost:8090 is also sent to localhost:3000.
 */
export async function getServerUser(): Promise<User | null> {
  const session = cookies().get("session_id")?.value;
  if (!session) return null;
  try {
    const res = await fetch(`${INTERNAL_API_URL}/auth/me`, {
      headers: { Cookie: `session_id=${session}` },
      cache: "no-store",
    });
    if (!res.ok) return null;
    return (await res.json()) as User;
  } catch {
    return null;
  }
}
