import { resolveBackendOrigin } from "../backend-origin";
import type { components, paths } from "./openapi.generated";

export type ApiPath = keyof paths;
export type Schemas = components["schemas"];
export type SessionResponse = Schemas["SessionResponse"];
export type LoginRequest = Schemas["LoginRequest"];
export type LoginResponse = Schemas["LoginResponse"];
export type LogoutResponse = Schemas["LogoutResponse"];
export type UniverseOverviewResponse = Schemas["UniverseOverviewResponse"];
export type PanelCoverageResponse = Schemas["PanelCoverageResponse"];
export type CoverageDecisionDto = Schemas["CoverageDecisionDto"];
export type MacroPanelResponse = Schemas["MacroPanelResponse"];
export type StrategyDecisionItem = Schemas["StrategyDecisionItemDto"];
export type WidePanelCell = Schemas["WidePanelCellDto"];
export type EntityDisplayItem = Schemas["EntityDisplayItem"];
export type RankingsResponse = Schemas["RankingsResponse"];
export type FactorCatalogItem = Schemas["FactorCatalogItemDto"];
export type FactorCategoryGroup = Schemas["FactorCategoryGroupDto"];
export type FactorForestNode = Schemas["FactorForestNodeDto"];
export type FactorTree = Schemas["FactorTreeDto"];
export type PegConventionCell = Schemas["PegConventionCellDto"];
export type ObservationVintage = Schemas["ObservationVintageDto"];
export type TraceResponse = Schemas["TraceResponse"];
export type EntityDetailResponse = Schemas["EntityDetailResponse"];
export type SupplyChainExposure = Schemas["SupplyChainExposure"];
export type AnalystRatings = Schemas["AnalystRatings"];
export type IssuerModuleUnavailable = Schemas["IssuerModuleUnavailable"];
export type ThemesResponse = Schemas["ThemesResponse"];
export type FundValuationsResponse = Schemas["FundValuationsResponse"];
export type BacktestRunsResponse = Schemas["BacktestRunsResponse"];
export type BacktestRun = Schemas["BacktestRunDto"];
export type BacktestDetailResponse = Schemas["BacktestDetailResponse"];
export type BacktestValuation = Schemas["BacktestValuationDto"];
export type LibraryReportResponse = Schemas["LibraryReportResponse"];
export type DocumentListResponse = Schemas["DocumentListResponse"];
export type DocumentDetailResponse = Schemas["DocumentDetailResponse"];
export type CreateDocumentRequest = Schemas["CreateDocumentRequest"];
export type CreateDocumentResponse = Schemas["CreateDocumentResponse"];
export type DeleteDocumentResponse = Schemas["DeleteDocumentResponse"];
export type CardExportRequest = Schemas["CardExportRequest"];
export type CardExportResponse = Schemas["CardExportResponse"];
export type ResearchCardSummary = Schemas["ResearchCardSummaryDto"];
export type ResearchCardListResponse = Schemas["ResearchCardListResponse"];
export type OpsOverviewResponse = Schemas["OpsOverviewResponse"];
export type DatahubStatsResponse = Schemas["DatahubStatsResponse"];
export type AdminSettingsResponse = Schemas["AdminSettingsResponse"];
export type TriggerPipelineRequest = Schemas["TriggerPipelineRequest"];
export type TriggerPipelineResponse = Schemas["TriggerPipelineResponse"];
export type TriggerBacktestRequest = Schemas["TriggerBacktestRequest"];
export type TriggerBacktestResponse = Schemas["TriggerBacktestResponse"];
export type HeadRollbackRequest = Schemas["HeadRollbackRequest"];
export type HeadRollbackResponse = Schemas["HeadRollbackResponse"];

function apiRoute<P extends ApiPath>(template: P, params: Record<string, string> = {}): string {
  return (template as string).replace(/\{([^}]+)\}/g, (_, key: string) => encodeURIComponent(params[key] ?? ""));
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  constructor(status: number, detail: string) {
    super(`API ${status}: ${detail}`);
    this.status = status;
    this.detail = detail;
  }
}

export function getBackendBaseUrl(): string {
  return typeof window !== "undefined" ? "" : resolveBackendOrigin();
}

export interface RequestOpts {
  cookieHeader?: string;
  authorization?: string;
  requestId?: string;
  traceparent?: string;
  tracestate?: string;
}

type FetchFn = typeof fetch;
let fetchOverride: FetchFn | null = null;
export function __setApiFetch(fn: FetchFn | null): void {
  fetchOverride = fn;
}

export async function apiRequest<T>(path: string, init: RequestInit & RequestOpts = {}): Promise<T> {
  const { cookieHeader, authorization, requestId, traceparent, tracestate, ...rest } = init;
  const headers = new Headers(rest.headers);
  if (!headers.has("content-type") && rest.body !== undefined) headers.set("content-type", "application/json");
  if (cookieHeader) headers.set("cookie", cookieHeader);
  if (authorization) headers.set("authorization", authorization);
  if (requestId && !headers.has("x-request-id")) headers.set("x-request-id", requestId);
  if (traceparent && !headers.has("traceparent")) headers.set("traceparent", traceparent);
  if (tracestate && !headers.has("tracestate")) headers.set("tracestate", tracestate);
  const res = await (fetchOverride ?? fetch)(`${getBackendBaseUrl()}${path}`, { ...rest, headers, credentials: "include", cache: "no-store" });
  if (!res.ok) {
    let detail = res.statusText;
    try { const p = (await res.json()) as { detail?: string; error?: string }; detail = p.detail || p.error || detail; } catch {}
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

function qs(params: Record<string, string | number | readonly string[] | undefined | null>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (Array.isArray(v)) {
      for (const item of v) if (item !== undefined && item !== null && String(item) !== "") sp.append(k, String(item));
    } else if (v !== undefined && v !== null && String(v) !== "") {
      sp.set(k, String(v));
    }
  }
  const encoded = sp.toString();
  return encoded ? `?${encoded}` : "";
}

const json = <T>(path: string, body: unknown, opts?: RequestOpts) =>
  apiRequest<T>(path, { method: "POST", body: JSON.stringify(body), ...opts });

export const api = {
  getSession: (opts?: RequestOpts) => apiRequest<SessionResponse>(apiRoute("/api/v1/auth/session"), opts),
  login: (body: LoginRequest) => json<LoginResponse>(apiRoute("/api/v1/auth/login"), body),
  logout: () => apiRequest<LogoutResponse>(apiRoute("/api/v1/auth/logout"), { method: "POST" }),
  getPanelUniverses: (opts?: RequestOpts) => apiRequest<UniverseOverviewResponse>(apiRoute("/api/v1/panel/universes"), opts),
  getPanelCoverage: (params?: { strategy_id?: string; universe?: string; cutoff?: string; node_key?: string; issuer_id?: string; limit?: number }, opts?: RequestOpts) =>
    apiRequest<PanelCoverageResponse>(`${apiRoute("/api/v1/panel/coverage")}${qs(params ?? {})}`, opts),
  getPanelMacro: (opts?: RequestOpts) => apiRequest<MacroPanelResponse>(apiRoute("/api/v1/panel/macro"), opts),
  getRankings: (
    params?: {
      strategy_id?: string;
      universe?: string;
      cutoff?: string;
      convention?: string;
      factor_key?: string;
      sort_dir?: string;
      q?: string;
      offset?: number;
      limit?: number;
    },
    opts?: RequestOpts,
  ) =>
    apiRequest<RankingsResponse>(`${apiRoute("/api/v1/strategy/rankings")}${qs(params ?? {})}`, opts),
  listBacktests: (params: number | { limit?: number; strategy_key?: string } = 20, opts?: RequestOpts) => {
    const query = typeof params === "number" ? { limit: params } : params;
    return apiRequest<BacktestRunsResponse>(`${apiRoute("/api/v1/strategy/backtests")}${qs(query)}`, opts);
  },
  triggerBacktest: (body: TriggerBacktestRequest = {}, opts?: RequestOpts) =>
    json<TriggerBacktestResponse>(apiRoute("/api/v1/strategy/backtests/trigger"), body, opts),
  getBacktest: (runId: string, opts?: RequestOpts) =>
    apiRequest<BacktestDetailResponse>(apiRoute("/api/v1/strategy/backtests/{run_id}", { run_id: runId }), opts),
  getFunds: (opts?: RequestOpts) => apiRequest<FundValuationsResponse>(apiRoute("/api/v1/entities/holdings"), opts),
  getThemes: (opts?: RequestOpts) => apiRequest<ThemesResponse>(apiRoute("/api/v1/entities/themes"), opts),
  getTrace: (params: { issuer_id: string; cutoff?: string; node_key?: string }, opts?: RequestOpts) =>
    apiRequest<TraceResponse>(`${apiRoute("/api/v1/entities/trace")}${qs(params)}`, opts),
  getEntity: (issuerId: string, opts?: RequestOpts, convention?: string) =>
    apiRequest<EntityDetailResponse>(`${apiRoute("/api/v1/entities/{issuer_id}", { issuer_id: issuerId })}${qs({ convention })}`, opts),
  getLibraryReport: (params?: { report_kind?: string; target_entity_ids?: string | readonly string[]; cutoff_at?: string; format?: "json" | "markdown" }, opts?: RequestOpts) =>
    apiRequest<LibraryReportResponse>(`${apiRoute("/api/v1/library/reports")}${qs(params ?? {})}`, opts),
  listCards: (params?: { card_kind?: string; universe?: string; limit?: number; offset?: number }, opts?: RequestOpts) =>
    apiRequest<ResearchCardListResponse>(`${apiRoute("/api/v1/library/cards")}${qs(params ?? {})}`, opts),
  exportCard: (body: CardExportRequest, opts?: RequestOpts) => json<CardExportResponse>(apiRoute("/api/v1/library/cards/export"), body, opts),
  listDocuments: (params?: { limit?: number; before_created_at?: string; before_document_id?: string }, opts?: RequestOpts) =>
    apiRequest<DocumentListResponse>(`${apiRoute("/api/v1/library/documents")}${qs(params ?? {})}`, opts),
  createDocument: (body: CreateDocumentRequest, opts?: RequestOpts) => json<CreateDocumentResponse>(apiRoute("/api/v1/library/documents"), body, opts),
  getDocument: (documentId: string, opts?: RequestOpts) =>
    apiRequest<DocumentDetailResponse>(apiRoute("/api/v1/library/documents/{document_id}", { document_id: documentId }), opts),
  deleteDocument: (documentId: string, opts?: RequestOpts) =>
    apiRequest<DeleteDocumentResponse>(apiRoute("/api/v1/library/documents/{document_id}", { document_id: documentId }), { method: "DELETE", ...opts }),
  getAdminOps: (opts?: RequestOpts) => apiRequest<OpsOverviewResponse>(apiRoute("/api/v1/admin/ops"), opts),
  triggerPipeline: (body: TriggerPipelineRequest, opts?: RequestOpts) => json<TriggerPipelineResponse>(apiRoute("/api/v1/admin/triggers"), body, opts),
  getAdminDatahub: (opts?: RequestOpts) => apiRequest<DatahubStatsResponse>(apiRoute("/api/v1/admin/datahub"), opts),
  getAdminSettings: (opts?: RequestOpts) => apiRequest<AdminSettingsResponse>(apiRoute("/api/v1/admin/settings"), opts),
  rollbackHead: (body: HeadRollbackRequest, opts?: RequestOpts) => json<HeadRollbackResponse>(apiRoute("/api/v1/admin/head-rollback"), body, opts),
};
