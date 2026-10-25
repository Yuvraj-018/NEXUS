import { redirect } from "next/navigation";
import { AuthProvider } from "@/lib/auth";
import { getServerUser } from "@/lib/auth-server";

// Runs on the server for every request to a protected page, so signed-out visitors are redirected before
// any app code or data reaches the browser.
export default async function ProtectedLayout({ children }: { children: React.ReactNode }) {
  const user = await getServerUser();
  if (!user) redirect("/login");
  return <AuthProvider user={user}>{children}</AuthProvider>;
}
