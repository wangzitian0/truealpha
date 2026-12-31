import Link from "next/link";
import { formatPrincipalLabel } from "@/client/format";
import { IconOperate } from "@/components/icons";
import { SignOutButton } from "@/components/sign-out-button";
import { getServerPrincipal } from "@/server/auth/request-context";

export async function AppChrome() {
  let principal = null;
  try {
    principal = await getServerPrincipal();
  } catch {
    return null;
  }
  if (!principal) return null;
  const isAdministrator = principal.principalKind === "administrator";

  return (
    <div className="ml-auto flex min-w-0 items-center gap-1.5 sm:gap-2.5 text-sm">
      {isAdministrator && (
        <Link
          href="/admin"
          data-world-switch="admin"
          className="inline-flex shrink-0 items-center gap-1 rounded-full border border-amber-400/40 bg-amber-500/10 px-2 py-1.5 text-[11px] font-semibold text-amber-300 transition hover:border-amber-400 hover:bg-amber-500/20 hover:text-amber-200 active:opacity-80 sm:gap-1.5 sm:px-3 sm:text-xs"
        >
          <IconOperate className="h-3.5 w-3.5" />
          <span>Operate</span>
        </Link>
      )}
      <span
        data-signed-in-as="true"
        className="max-w-[5rem] truncate rounded-full border border-border/80 bg-card-elevated/80 px-2 py-1 text-[11px] font-medium text-muted-foreground sm:max-w-[14rem] sm:px-2.5 sm:text-xs"
        title={`${principal.context.principalId} · ${principal.context.tenantId}`}
      >
        {formatPrincipalLabel(principal.context.principalId) ?? principal.context.principalId}
      </span>
      <SignOutButton />
    </div>
  );
}
