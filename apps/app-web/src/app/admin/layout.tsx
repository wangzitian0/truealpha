import Link from "next/link";
import { redirect } from "next/navigation";
import { IconArrowLeft, IconOperate } from "@/components/icons";
import { OperateNav } from "@/components/operate-nav";
import { getServerPrincipal } from "@/server/auth/request-context";

export const dynamic = "force-dynamic";

export default async function AdminLayout({ children }: { children: React.ReactNode }) {
  const principal = await getServerPrincipal();
  if (!principal) redirect("/login?from=%2Fadmin");
  if (principal.principalKind !== "administrator") {
    return (
      <section aria-labelledby="admin-denied-heading" className="space-y-4">
        <h1 id="admin-denied-heading" className="text-2xl font-bold tracking-tight">Operate</h1>
        <p role="status" className="rounded-2xl border border-amber-500/40 bg-card p-5 text-sm text-amber-300">
          Access denied. This area requires a verified administrator identity.
        </p>
      </section>
    );
  }
  return (
    <div className="space-y-6">
      <div className="h-[3px] w-full rounded-full bg-gradient-to-r from-amber-500 via-amber-400 to-amber-500/30" aria-hidden="true" />
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center" data-operate-chrome="true">
        <div className="flex items-center justify-between gap-3 sm:contents">
          <span className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-amber-300">
            <IconOperate className="h-4 w-4" />
            <span>Operate</span>
          </span>
          <Link
            href="/research"
            data-world-switch="research"
            className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:order-last sm:ml-auto"
          >
            <IconArrowLeft className="h-3.5 w-3.5" />
            <span>Research</span>
          </Link>
        </div>
        <OperateNav />
        <span className="hidden text-xs text-muted-foreground lg:inline">
          — administrator world, separately server-gated from research
        </span>
      </div>
      {children}
    </div>
  );
}
