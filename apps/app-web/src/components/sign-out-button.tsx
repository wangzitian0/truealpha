"use client";

import { useEffect, useState } from "react";
import { api } from "@/client/api";
import { IconSignOut } from "@/components/icons";

export function SignOutButton() {
  const [submitting, setSubmitting] = useState(false);
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => {
    setHydrated(true);
  }, []);

  async function signOut() {
    setSubmitting(true);
    try {
      await api.logout();
    } catch {
      // Redirect even when session already cleared
    } finally {
      window.location.assign("/login");
    }
  }

  return (
    <button
      type="button"
      onClick={signOut}
      disabled={submitting}
      data-sign-out="true"
      data-hydrated={hydrated ? "true" : undefined}
      aria-label="Sign out"
      className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-border/90 bg-card/80 px-2.5 py-1.5 text-xs font-medium text-gray-300 transition hover:border-accent/60 hover:text-white active:opacity-80 disabled:opacity-50 sm:px-3"
    >
      <IconSignOut className="h-3.5 w-3.5" />
      <span className="max-sm:sr-only">{submitting ? "Signing out…" : "Sign out"}</span>
    </button>
  );
}
