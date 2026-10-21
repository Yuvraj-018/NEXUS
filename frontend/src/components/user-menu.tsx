"use client";

import { SignOutIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { signOutUrl, useAuth } from "@/lib/auth";

export function UserMenu() {
  const user = useAuth();
  return (
    <div className="flex items-center gap-2">
      <a
        href={`https://github.com/${user.username}`}
        target="_blank"
        rel="noreferrer"
        className="flex items-center gap-2 rounded-md px-1.5 py-1 transition-colors hover:bg-raised"
      >
        {/* eslint-disable-next-line @next/next/no-img-element -- GitHub serves avatars at the requested size already */}
        <img src={`${user.avatar_url}${user.avatar_url.includes("?") ? "&" : "?"}s=64`} alt="" width={32} height={32} className="size-8 rounded-full border border-border" />
        <span className="hidden text-sm text-foreground sm:inline">{user.username}</span>
      </a>
      <Tooltip>
        <TooltipTrigger asChild>
          {/* A full navigation, not fetch: the backend clears the HttpOnly cookie and redirects to /login. */}
          <Button variant="ghost" size="icon" asChild>
            <a href={signOutUrl} aria-label="Sign out">
              <SignOutIcon />
            </a>
          </Button>
        </TooltipTrigger>
        <TooltipContent>Sign out</TooltipContent>
      </Tooltip>
    </div>
  );
}
