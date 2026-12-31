"use client";

import { useState, type FormEvent } from "react";
import { api, ApiError } from "@/client/api";
import { sanitizeRedirectPath } from "@/client/redirect";

export default function LoginPage() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await api.login({ email, password });
      const redirectTo = sanitizeRedirectPath(new URLSearchParams(window.location.search).get("from"));
      window.location.assign(redirectTo);
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 429
          ? "Too many attempts — try again later."
          : "Invalid email or password.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section
      aria-labelledby="login-heading"
      className="mx-auto mt-6 max-w-sm rounded-3xl border border-border/80 bg-card/90 p-6 shadow-2xl shadow-black/40 backdrop-blur-md sm:mt-14 sm:p-8"
    >
      <div className="mb-6 flex flex-col items-center text-center">
        <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl bg-gradient-to-tr from-blue-700 via-accent to-sky-400 text-2xl font-bold text-white shadow-lg shadow-accent/25">
          α
        </div>
        <h1 id="login-heading" className="text-2xl font-bold tracking-tight text-white">
          Sign in
        </h1>
        <p className="mt-1 text-xs text-muted-foreground">
          TrueAlpha Research Workbench
        </p>
      </div>
      <form onSubmit={handleSubmit} className="flex flex-col gap-4">
        <label className="flex flex-col gap-1.5 text-sm font-medium text-gray-200">
          Email
          <input
            type="email"
            required
            autoComplete="email"
            inputMode="email"
            enterKeyHint="next"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="you@example.com"
            className="min-h-[46px] rounded-xl border border-border bg-background/80 px-3.5 py-2.5 text-base text-white placeholder:text-muted-foreground/70 focus:border-accent sm:text-sm"
          />
        </label>
        <label className="flex flex-col gap-1.5 text-sm font-medium text-gray-200">
          Password
          <input
            type="password"
            required
            autoComplete="current-password"
            enterKeyHint="go"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Enter password"
            className="min-h-[46px] rounded-xl border border-border bg-background/80 px-3.5 py-2.5 text-base text-white placeholder:text-muted-foreground/70 focus:border-accent sm:text-sm"
          />
        </label>
        {error && (
          <p
            role="alert"
            className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-300"
          >
            {error}
          </p>
        )}
        <button
          type="submit"
          disabled={submitting}
          className="mt-1 min-h-[48px] w-full rounded-xl bg-accent px-4 py-2.5 text-sm font-semibold text-white shadow-lg shadow-accent/25 transition hover:bg-accent-hover active:opacity-85 disabled:opacity-50"
        >
          {submitting ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </section>
  );
}
