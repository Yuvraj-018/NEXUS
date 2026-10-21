"use client";

import { useState } from "react";
import { PlusIcon } from "@primer/octicons-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { indexRepo } from "@/lib/api";

const REPO_PATTERN = /^[\w.-]+\/[\w.-]+$/;

export function AddRepoDialog({ onAdded }: { onAdded: (repoId: string) => void }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const name = value.trim().replace(/^https?:\/\/github\.com\//, "").replace(/\.git$/, "");
    if (!REPO_PATTERN.test(name)) {
      setError("Use the owner/name form, for example psf/requests.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const { repo_id } = await indexRepo(name);
      onAdded(repo_id);
      setOpen(false);
      setValue("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not queue indexing.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="outline" className="w-full justify-center">
          <PlusIcon /> Add repository
        </Button>
      </DialogTrigger>
      <DialogContent className="border-border bg-surface sm:max-w-md">
        <form onSubmit={submit}>
          <DialogHeader>
            <DialogTitle>Add a repository</DialogTitle>
            <DialogDescription>
              Public repositories index right away. Private ones need the GitHub App installed on them.
            </DialogDescription>
          </DialogHeader>
          <Input
            autoFocus
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="owner/name"
            className="mt-4 font-mono"
            aria-invalid={!!error}
          />
          {error && <p className="mt-2 text-sm text-destructive">{error}</p>}
          <DialogFooter className="mt-5">
            <Button type="submit" disabled={submitting || !value.trim()}>
              {submitting ? "Queuing…" : "Index repository"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
