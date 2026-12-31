"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { IconOperate } from "@/components/icons";

/** Renders the Operate switch link only outside /admin so Operate chrome never duplicates itself. */
export function WorldSwitchAdminLink() {
  const pathname = usePathname();
  if (pathname?.startsWith("/admin")) return null;
  return (
    <Link
      href="/admin"
      data-world-switch="admin"
      className="inline-flex shrink-0 items-center gap-1 rounded-full border border-amber-400/40 bg-amber-500/10 px-2.5 py-1 text-[11px] font-semibold text-amber-300 transition hover:border-amber-400 hover:bg-amber-500/20 hover:text-amber-200 active:opacity-80 sm:gap-1.5 sm:px-3 sm:py-1.5 sm:text-xs"
    >
      <IconOperate className="h-3.5 w-3.5" />
      <span>Operate</span>
    </Link>
  );
}
