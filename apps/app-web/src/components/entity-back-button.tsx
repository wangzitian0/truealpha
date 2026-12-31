"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { IconArrowLeft } from "@/components/icons";

const DEFAULT_BACK = { href: "/research/rankings", label: "Rankings" };
const STORAGE_KEY = "ta_last_section";

/** Dynamic back pill that restores the last visited /research/* list section without polluting entity URLs. */
export function EntityBackButton() {
  const [target, setTarget] = useState(DEFAULT_BACK);

  useEffect(() => {
    try {
      const raw = window.sessionStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw) as { href?: string; label?: string };
      if (
        typeof parsed?.href === "string" &&
        parsed.href.startsWith("/research/") &&
        !parsed.href.startsWith("/research/entities/") &&
        typeof parsed?.label === "string" &&
        parsed.label.trim().length > 0
      ) {
        setTarget({ href: parsed.href, label: parsed.label.trim() });
      }
    } catch {
      // Ignore storage access errors in private browsing.
    }
  }, []);

  return (
    <Link
      href={target.href}
      className="inline-flex min-h-[36px] shrink-0 items-center gap-1 rounded-full border border-border/90 bg-card-elevated/80 px-3 py-1 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-0"
    >
      <IconArrowLeft className="h-3.5 w-3.5" />
      <span>{target.label}</span>
    </Link>
  );
}
