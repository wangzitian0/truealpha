import { ApiError, api, type RequestOpts } from "@/client/api";

export const SESSION_COOKIE_NAME = "truealpha_session";

export interface SessionPrincipal {
  principalId: string;
  tenantId: string;
  principalKind: "member" | "administrator" | "service";
}

export async function resolveSessionPrincipal(opts?: RequestOpts): Promise<SessionPrincipal | null> {
  if (!opts?.cookieHeader && !opts?.authorization) return null;
  try {
    const res = await api.getSession(opts);
    if (!res.authenticated || !res.principal_id || !res.tenant_id || !res.principal_kind) return null;
    return {
      principalId: res.principal_id,
      tenantId: res.tenant_id,
      principalKind: res.principal_kind,
    };
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return null;
    throw err;
  }
}
