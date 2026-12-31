"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

const OPERATE_LINKS: readonly { href: string; label: string }[] = [
  { href: "/admin", label: "Operations" },
  { href: "/admin/datahub", label: "DataHub" },
  { href: "/admin/settings", label: "Settings" },
];

export function OperateNav() {
  const pathname = usePathname();
  return (
    <nav
      aria-label="Operate navigation"
      className="ios-segmented w-full overflow-x-auto no-scrollbar sm:w-auto"
    >
      {OPERATE_LINKS.map((link) => {
        const current =
          link.href === "/admin"
            ? pathname === "/admin"
            : pathname === link.href || pathname.startsWith(`${link.href}/`);
        return (
          <Link
            key={link.href}
            href={link.href}
            aria-current={current ? "page" : undefined}
            className={
              current
                ? "flex-1 rounded-lg bg-amber-500/20 px-3 py-2 text-center text-xs font-semibold text-amber-200 ring-1 ring-inset ring-amber-400/40 transition sm:flex-none sm:py-1.5"
                : "flex-1 rounded-lg px-3 py-2 text-center text-xs font-medium text-gray-300 transition hover:bg-card-elevated hover:text-white sm:flex-none sm:py-1.5"
            }
          >
            {link.label}
          </Link>
        );
      })}
    </nav>
  );
}
