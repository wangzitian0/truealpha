import Link from "next/link";
import { redirect } from "next/navigation";
import { IconArrowLeft } from "@/components/icons";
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
    <div className="space-y-3.5 sm:space-y-5">
      <div className="flex items-center justify-between gap-2" data-operate-chrome="true">
        <OperateNav />
        <Link
          href="/research"
          data-world-switch="research"
          className="inline-flex min-h-[36px] shrink-0 items-center gap-1 rounded-full border border-border bg-card-elevated/80 px-2.5 py-1 text-[11px] font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-0 sm:px-3 sm:py-1.5 sm:text-xs"
        >
          <IconArrowLeft className="h-3.5 w-3.5" />
          <span>Research</span>
        </Link>
      </div>
      {children}
    </div>
  );
}
