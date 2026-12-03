import { notFound, redirect } from "next/navigation";
import { ApiError, type RequestOpts } from "@/client/api";
import { getServerPrincipal, type ServerPrincipal } from "@/server/auth/request-context";

export async function loadAuthed<T>(
  fromPath: string,
  loader: (opts: RequestOpts) => Promise<T>,
  opts: { admin?: boolean; notFoundOn404?: boolean } = {},
): Promise<{ data: T | null; error: string | null; principal: ServerPrincipal | null }> {
  let principal: ServerPrincipal | null;
  try {
    principal = await getServerPrincipal();
  } catch (err) {
    return { data: null, error: err instanceof Error ? err.message : String(err), principal: null };
  }
  if (!principal) {
    redirect(`/login?from=${encodeURIComponent(fromPath)}`);
  }
  if (opts.admin && principal.principalKind !== "administrator") {
    return { data: null, error: "Administrator access required.", principal };
  }
  try {
    return { data: await loader(principal.requestOpts), error: null, principal };
  } catch (err) {
    if (err instanceof ApiError && opts.notFoundOn404 && err.status === 404) notFound();
    if (err instanceof ApiError && err.status === 401) {
      redirect(`/login?from=${encodeURIComponent(fromPath)}`);
    }
    if (err instanceof ApiError && err.status === 403) {
      return { data: null, error: err.detail || "Forbidden", principal };
    }
    return { data: null, error: err instanceof Error ? err.message : String(err), principal };
  }
}
