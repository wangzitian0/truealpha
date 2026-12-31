import { formatPrincipalLabel } from "@/client/format";
import { SignOutButton } from "@/components/sign-out-button";
import { WorldSwitchAdminLink } from "@/components/world-switch-admin-link";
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
      {isAdministrator && <WorldSwitchAdminLink />}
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
