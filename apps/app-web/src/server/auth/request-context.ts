import { cache } from "react";
import { cookies, headers } from "next/headers";
import type { RequestOpts } from "@/client/api";
import { SESSION_COOKIE_NAME, resolveSessionPrincipal } from "./session";

export interface ServerPrincipal {
  principalKind: "member" | "administrator" | "service";
  context: { principalId: string; tenantId: string; contextId: string };
  requestOpts: RequestOpts;
}

export const getServerRequestOpts = cache(async (): Promise<RequestOpts> => {
  const cookieStore = await cookies();
  const headerStore = await headers();
  const sessionCookie = cookieStore.get(SESSION_COOKIE_NAME);
  const cookieHeader = sessionCookie ? `${SESSION_COOKIE_NAME}=${sessionCookie.value}` : undefined;
  const authorization = headerStore.get("authorization") ?? undefined;
  const requestId = headerStore.get("x-request-id") ?? undefined;
  const traceparent = headerStore.get("traceparent") ?? undefined;
  const tracestate = headerStore.get("tracestate") ?? undefined;
  return { cookieHeader, authorization, requestId, traceparent, tracestate };
});

export const getServerPrincipal = cache(async (): Promise<ServerPrincipal | null> => {
  const requestOpts = await getServerRequestOpts();
  const session = await resolveSessionPrincipal(requestOpts);
  if (!session) return null;
  return {
    principalKind: session.principalKind,
    context: {
      principalId: session.principalId,
      tenantId: session.tenantId,
      contextId: `ctx:web:${session.principalId}`,
    },
    requestOpts,
  };
});
