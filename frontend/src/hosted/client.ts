const errors: Record<string, string> = {
  sign_in_required: "ChatGPT로 로그인해 주세요.",
  session_required: "세션이 만료되었거나 철회되었습니다. 다시 로그인해 주세요.",
  invitation_invalid: "이 이메일의 유효한 일회용 초대 코드를 확인해 주세요.",
  permission_required: "이 계정에는 접근 권한이 없습니다.",
  origin_denied: "현재 접속 주소에서 요청을 확인하지 못했습니다. 페이지를 다시 열고 시도해 주세요.",
  not_found: "요청한 저장물을 찾을 수 없습니다.",
  invalid_input: "입력한 데이터의 형식과 합계를 확인해 주세요.",
  portfolio_changed: "저장 내역이 변경됐습니다. 다시 불러온 후 시도하세요.",
  analysis_unavailable: "현재 이 계정에서 해당 AI 분석을 실행할 수 없습니다.",
  analysis_already_saved: "이 보고서에 이미 같은 분석 결과가 저장되어 있습니다.",
  deep_symbol_limit: "종목 수가 심층 분석 범위를 초과합니다.",
  quota_exhausted: "사용 가능 횟수 또는 예산에 도달했습니다.",
  queue_full: "대기 중인 작업이 많습니다. 잠시 후 다시 요청해 주세요.",
  intent_conflict: "분석 요청이 이미 등록되어 있습니다.",
  billing_unknown: "청구 내역이 확인될 때까지 새 AI 분석을 실행할 수 없습니다. 운영자 정산 후 다시 시도해 주세요.",
  input_limit: "입력 길이가 정책 상한을 초과해 분석을 시작하지 않았습니다.",
  tokenizer_unavailable: "입력 길이를 확인할 수 없어 분석을 시작하지 않았습니다.",
  summary_only_provider: "현재 제공자는 소형 모델 요약만 지원해 이 분석을 실행할 수 없습니다.",
  unsupported_role: "지원하지 않는 분석 역할이라 실행을 시작하지 않았습니다.",
  provider_not_configured: "모델 제공자가 설정되지 않아 분석을 시작하지 않았습니다.",
  call_limit: "작업의 호출·토큰·금액 상한에 도달해 더 이상 호출하지 않았습니다.",
  output_limit: "출력 길이가 정책 상한을 초과해 분석을 시작하지 않았습니다.",
  summary_incomplete: "요약 지표 일부가 누락되어 결과를 저장하지 않았습니다.",
  service_unavailable: "서비스 연결을 확인하고 다시 시도해 주세요.",
  report_limit: "보고서는 최대 100개 저장할 수 있습니다.",
  deadline: "작업 시간 한도에 도달했습니다.",
  verification_failed: "결과 검증에 실패했습니다.",
  stage_incomplete: "일부 분석 단계의 근거 또는 결과가 부족합니다.",
  worker_interrupted: "분석 작업이 중단되었습니다.",
  analysis_interrupted: "분석을 계속할 수 없습니다.",
  queue_expired: "작업 대기 시간이 만료되었습니다.",
  invalid_response: "서버 응답 형식이 예상과 다릅니다. 다시 불러와 주세요.",
  consent_required: "이용 약관·개인정보·면책 안내에 동의해야 계속할 수 있습니다.",
  rate_limited: "요청이 너무 잦습니다. 잠시 후 다시 시도해 주세요.",
  trusted_protected: "지인으로 표시된 계정은 보호되어 있습니다. 먼저 지인 표시를 해제하세요.",
  invite_unused: "아직 사용되지 않은 초대 코드입니다. 계보 조치는 가입한 계정에만 가능합니다.",
  funding_conflict: "같은 분석이 다른 비용 부담으로 이미 진행 중입니다. 완료되거나 취소된 뒤 다시 요청하세요.",
  provider_budget_breach: "예산 상한 초과로 해당 비용 부담의 분석이 잠시 중단됐습니다. 잠시 후 다시 시도하세요.",
  byok_key_deleted: "개인 API 키가 삭제되어 작업이 취소됐습니다.",
  byok_unavailable: "현재 개인 API 키(BYOK) 사용이 켜져 있지 않습니다.",
  data_byok_unavailable: "현재 개인 데이터 키 등록이 켜져 있지 않습니다.",
  byok_key_required: "등록된 개인 API 키가 없습니다. 계정 설정에서 키를 먼저 등록하세요.",
  data_unavailable: "저장 데이터를 현재 읽을 수 없습니다. 운영자에게 문의하세요.",
  // Job cancellation/failure reasons (reasonLabel): every code the
  // backend writes must read as Korean, never as a raw code.
  permission_revoked: "심층 분석 권한이 회수되어 작업이 취소됐습니다.",
  ai_stopped: "운영자가 AI 분석을 중지해 작업이 취소됐습니다.",
  membership_revoked: "계정 접근이 철회되어 작업이 취소됐습니다.",
  session_revoked: "세션이 철회되어 작업이 취소됐습니다.",
  account_deleted: "계정이 삭제되어 작업이 취소됐습니다.",
  report_deleted: "보고서가 삭제되어 작업이 취소됐습니다.",
  user_cancelled: "사용자가 작업을 취소했습니다.",
  lease_lost: "작업 실행 권한이 만료되어 중단됐습니다.",
  deadline_partial: "시간 한도에 도달해 일부만 완료됐습니다.",
  usage_unconfirmed: "사용량 정산이 확인되지 않아 작업을 마치지 못했습니다.",
};

export class ApiError extends Error {
  constructor(public status: number, public code: string) {
    super(errors[code] ?? "요청을 완료할 수 없습니다.");
  }
}
export const describe = (error: unknown) => error instanceof Error ? error.message : "요청을 완료할 수 없습니다.";
const metricLabels: Record<string, string> = {
  position_count: "보유 종목 수",
  top_weight_pct: "최대 비중",
  top_three_weight_pct: "상위 3종목 합산 비중",
};
// Job reasons may carry a detail suffix ("summary_incomplete:<metrics>");
// show the base label plus the named missing metrics, never raw codes.
export const reasonLabel = (reason: string) => {
  const [base, detail] = reason.split(":", 2);
  const label = errors[base] ?? reason;
  if (base === "summary_incomplete" && detail) {
    const missing = detail.split(",").map(name => metricLabels[name] ?? name);
    return `${label} 누락: ${missing.join(", ")}`;
  }
  return label;
};
export const apiUrl = (route: string) => "/api/hosted" + route;

// Minimal response validation: the hosted API is same-origin, but a
// gateway error page, a stale deploy or a schema drift must surface as
// a readable error here instead of crashing a panel mid-render (or,
// worse, being trusted as portfolio/report data). Validators check
// only the fields the UI dereferences unconditionally.
export const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string =>
  typeof value === "string" && value.length > 0;
const isNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);
// Optional field: absent is fine, present-but-wrong-type is drift the
// render would trip over (e.g. `.slice` / `.map` on a non-string/array).
const optional = (value: unknown, check: (item: unknown) => boolean) =>
  value === undefined || check(value);
const stringList = (value: unknown) =>
  Array.isArray(value) && value.every(item => typeof item === "string");

export const validSession = (value: unknown) => isRecord(value) &&
  (["login", "invitation"].includes(String(value.state)) && isString(value.terms_version) &&
   typeof value.consent_required === "boolean" && typeof value.account_exists === "boolean" &&
   typeof value.blocked === "boolean") ||
  (isRecord(value) && (value.state === "consent" || value.state === "data_rights") &&
   isString(value.terms_version) && isString(value.account_id) &&
   isNumber(value.backup_retention_days)) ||
  (isRecord(value) && value.state === "authenticated" && isString(value.account_id) &&
   isString(value.email) && (value.role === "admin" || value.role === "member") &&
   isNumber(value.backup_retention_days) &&
   isRecord(value.quota) && isNumber(value.quota.day_jobs) && isNumber(value.quota.month_jobs) &&
   // The reports panel prints all three limits unconditionally.
   isRecord(value.analysis_limits) && isNumber(value.analysis_limits.deep_symbols) &&
   isNumber(value.analysis_limits.summary_calls) && isNumber(value.analysis_limits.deep_calls));
export const validSavedPortfolio = (value: unknown) => value === null ||
  (isRecord(value) && isString(value.revision) && isRecord(value.data) &&
   isString(value.data.as_of) &&
   ["priced", "value", "weight"].includes(String(value.data.basis)) &&
   // Every row is bound into editor inputs; a null or shapeless row
   // crashes the panel instead of surfacing as a readable error.
   Array.isArray(value.data.positions) && value.data.positions.every(row =>
     isRecord(row) && typeof row.symbol === "string" &&
     typeof row.market === "string" && typeof row.currency === "string"));
export const validReportList = (value: unknown) => Array.isArray(value) &&
  value.every(item => isRecord(item) && isString(item.id) && isNumber(item.created_at) &&
    isString(item.as_of) && isNumber(item.position_count));
export const validJobList = (value: unknown) => Array.isArray(value) &&
  value.every(item => isRecord(item) && isString(item.id) && isString(item.status) &&
    isString(item.report_id) &&
    (item.reason === null || item.reason === undefined || typeof item.reason === "string") &&
    (item.kind === "summary" || item.kind === "deep"));
// Scenario distribution: the panel calls `.toLocaleString` on the
// numeric fields whenever a method reports status "ok".
const validScenarioMethod = (value: unknown) => isRecord(value) &&
  isString(value.status) && (value.status !== "ok" ||
    (isNumber(value.median) && isNumber(value.p10) && isNumber(value.p90) &&
     isNumber(value.loss_frequency) && isNumber(value.sample_count)));
const validScenario = (value: unknown) => isRecord(value) &&
  typeof value.currency === "string" &&
  (value.reason === null || typeof value.reason === "string") &&
  // `coverage_pct !== null` gates a percent() call, so undefined crashes.
  (value.coverage_pct === null || isNumber(value.coverage_pct)) &&
  Array.isArray(value.horizons) && value.horizons.every(row =>
    isRecord(row) && isNumber(row.months) &&
    validScenarioMethod(row.rolling) && validScenarioMethod(row.monte_carlo)) &&
  Array.isArray(value.price_sources) && value.price_sources.every(source =>
    isRecord(source) && typeof source.symbol === "string") &&
  optional(value.fx_source, source => source === null ||
    (isRecord(source) && typeof source.symbol === "string"));
// Structured collection status / cross-review diagnostics (newer
// backend fields): optional for older reports, but when present the
// panel renders their entries/reasons, so a drifted shape must be
// rejected here instead of crashing or silently disappearing.
const validCollectionEntry = (value: unknown) => isRecord(value) &&
  typeof value.provider === "string" &&
  ["success", "partial", "failed"].includes(String(value.status)) &&
  typeof value.reason === "string" &&
  optional(value.symbol, symbol => symbol === null ||
    typeof symbol === "string");
const validCollectionStatus = (value: unknown) => isRecord(value) &&
  ["completed", "partial", "failed"].includes(String(value.status)) &&
  Array.isArray(value.entries) && value.entries.every(validCollectionEntry) &&
  optional(value.summary, summary => isRecord(summary) &&
    isNumber(summary.success) && isNumber(summary.partial) &&
    isNumber(summary.failed)) &&
  optional(value.sources, isNumber);
const validCrossReviewDiagnostic = (value: unknown) => isRecord(value) &&
  ["ok", "empty"].includes(String(value.status)) &&
  optional(value.comparison_count, isNumber) &&
  optional(value.checked_links, isNumber) &&
  optional(value.empty_reasons, stringList) &&
  optional(value.rejected, rows => Array.isArray(rows) &&
    rows.every(row => isRecord(row) &&
      typeof row.reason_code === "string"));
const validResearchV2 = (value: unknown) => isRecord(value) &&
  optional(value.collection_status, validCollectionStatus) &&
  optional(value.companies, companies => Array.isArray(companies) &&
    companies.every(company => isRecord(company) &&
      typeof company.symbol === "string" &&
      optional(company.collection_status, entries =>
        Array.isArray(entries) && entries.every(validCollectionEntry)) &&
      optional(company.cross_review_diagnostic,
               validCrossReviewDiagnostic) &&
      optional(company.synthesis_selection_audit, rows =>
        Array.isArray(rows) && rows.every(row => isRecord(row) &&
          typeof row.selected === "boolean" &&
          optional(row.exclusion_reason,
                   reason => typeof reason === "string")))));
export const validSavedReport = (value: unknown) => isRecord(value) && isString(value.id) &&
  isNumber(value.created_at) &&
  // Basic metrics are printed unconditionally (percent/toFixed/won).
  isRecord(value.basic) && isString(value.basic.as_of) &&
  typeof value.basic.valuation_source === "string" &&
  (value.basic.total_krw === null || typeof value.basic.total_krw === "string") &&
  isNumber(value.basic.position_count) && isNumber(value.basic.top_weight_pct) &&
  isNumber(value.basic.top_three_weight_pct) && isNumber(value.basic.concentration_hhi) &&
  validScenario(value.basic.scenario) &&
  isRecord(value.snapshot) &&
  optional(value.snapshot.warnings, stringList) &&
  Array.isArray(value.snapshot.positions) && value.snapshot.positions.every(row =>
    isRecord(row) && typeof row.symbol === "string" &&
    typeof row.market === "string" && typeof row.currency === "string" &&
    (row.value_krw === null || typeof row.value_krw === "string") &&
    isNumber(row.weight_pct) && typeof row.price_source === "string") &&
  // Summary/deep are optional, but when present the panel maps over
  // their inner lists and joins evidence ids without guards.
  optional(value.summary, summary => summary === null ||
    (isRecord(summary) && Array.isArray(summary.takeaways) &&
     summary.takeaways.every(point => isRecord(point) &&
       typeof point.metric === "string" && typeof point.text === "string"))) &&
  optional(value.deep, deep => deep === null ||
    (isRecord(deep) && isString(deep.status) && isRecord(deep.report) &&
     optional(deep.report.partial_reasons, stringList) &&
     optional(deep.report.warnings, stringList) &&
     optional(deep.report.collection_status, validCollectionStatus) &&
     optional(deep.report.research_v2, validResearchV2) &&
     optional(deep.report.sources, sources => Array.isArray(sources) &&
       sources.every(source => isRecord(source) &&
         typeof source.id === "string" && typeof source.title === "string" &&
         typeof source.provider === "string")) &&
     optional(deep.report.technical_analysis, rows => isRecord(rows) &&
       Object.values(rows).every(row => isRecord(row) &&
         optional(row.warnings, stringList) &&
         optional(row.signals, signals => Array.isArray(signals) &&
           signals.every(signal => isRecord(signal) &&
             typeof signal.indicator === "string" &&
             typeof signal.observation === "string")))) &&
     ["portfolio", "macro", "synthesis"].every(stage =>
       optional((deep.report as Record<string, unknown>)[stage], value =>
         isRecord(value) && optional(value.report, report =>
           isRecord(report) &&
           optional(report.findings, findings => Array.isArray(findings) &&
             findings.every(finding => isRecord(finding) &&
               typeof finding.subject === "string" &&
               typeof finding.claim === "string" &&
               stringList(finding.evidence_ids))) &&
           optional(report.limitations, stringList) &&
           optional(report.watchlist, stringList))))));
export const validInvite = (value: unknown) => isRecord(value) && isString(value.code);
// Admin rows dereference usage buckets, quota parts and cap amounts
// while sorting/rendering, so those inner fields are checked too.
const validUsageBucket = (value: unknown) => isRecord(value) &&
  isNumber(value.reports) && isNumber(value.jobs) && isNumber(value.tokens) &&
  isNumber(value.spent_micro_usd) && isNumber(value.held_micro_usd) &&
  isNumber(value.total_micro_usd);
const validCap = (value: unknown) => isRecord(value) &&
  isNumber(value.cap_micro_usd) && isNumber(value.used_micro_usd) &&
  isNumber(value.default_micro_usd);
export const validAdminState = (value: unknown) => isRecord(value) &&
  isString(value.admin_id) &&
  Array.isArray(value.members) && value.members.every(member =>
    isRecord(member) && isString(member.id) && isString(member.email) &&
    typeof member.trusted === "boolean" && typeof member.blocked === "boolean" &&
    isRecord(member.usage) && validUsageBucket(member.usage.today) &&
    validUsageBucket(member.usage.month) && validUsageBucket(member.usage.total) &&
    isRecord(member.quota) && isRecord(member.quota.overrides) &&
    isRecord(member.quota.effective) && isNumber(member.quota.effective.day_jobs) &&
    isNumber(member.quota.effective.month_jobs) &&
    isRecord(member.quota.remaining) && isNumber(member.quota.remaining.day_jobs) &&
    isNumber(member.quota.remaining.month_jobs) && isRecord(member.quota.ratio)) &&
  Array.isArray(value.invites) && value.invites.every(invite =>
    isRecord(invite) && isString(invite.id) && isString(invite.email) &&
    isNumber(invite.expires_at) && typeof invite.revoked === "boolean") &&
  Array.isArray(value.recent_members) && value.recent_members.every(member =>
    isRecord(member) && isString(member.id) && isString(member.email) &&
    isNumber(member.created_at)) &&
  isRecord(value.global_caps) && validCap(value.global_caps.day) &&
  validCap(value.global_caps.month) &&
  Array.isArray(value.usage) && value.usage.every(row =>
    isRecord(row) && isString(row.kind) && isNumber(row.jobs) &&
    isNumber(row.spent_micro_usd) && isNumber(row.held_micro_usd)) &&
  isRecord(value.queue) &&
  Array.isArray(value.audit) && value.audit.every(row =>
    isRecord(row) && isString(row.event) && isNumber(row.created_at)) &&
  (value.observability === undefined || (isRecord(value.observability) &&
    isRecord(value.observability.worker) &&
    Array.isArray(value.observability.alerts) &&
    isRecord(value.observability.jobs_24h) &&
    isRecord(value.observability.uncertain) &&
    isRecord(value.observability.encryption) &&
    isRecord(value.observability.encryption.inventory))) &&
  isString(value.provider) && typeof value.provider_configured === "boolean" &&
  (value.provider_model === null || isString(value.provider_model)) &&
  typeof value.ai_enabled === "boolean";
export type Terms = {version: string; draft: boolean; notice: string;
  backup_retention_days: number; disclaimer: string;
  sections: {title: string; body: string}[]};
// Consent must never be recorded against an empty terms body or a
// missing disclaimer: both are required, non-empty content.
export const validTerms = (value: unknown) => isRecord(value) && isString(value.version) &&
  isString(value.notice) && isString(value.disclaimer) &&
  isNumber(value.backup_retention_days) &&
  Array.isArray(value.sections) && value.sections.length > 0 &&
  value.sections.every(section =>
    isRecord(section) && isString(section.title) && isString(section.body));

export async function api<T>(route: string, method = "GET", body?: unknown,
                             validate?: (value: unknown) => boolean): Promise<T> {
  const response = await fetch(apiUrl(route), {
    method, credentials: "same-origin", cache: "no-store",
    headers: body === undefined ? undefined : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 204) return undefined as T;
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new ApiError(response.status, isRecord(data) && isString(data.error)
      ? data.error : "service_unavailable");
  }
  const data: unknown = await response.json().catch(() => {
    throw new ApiError(response.status, "invalid_response");
  });
  if (validate && !validate(data)) throw new ApiError(response.status, "invalid_response");
  return data as T;
}
// Exports require an explicit confirmation POST; the file is saved
// from the response blob so no bare GET link can trigger a download.
export type ExportDownload = {bytes: number | null; restorable: boolean | null};
export async function downloadExport(route: string, fallbackName: string): Promise<ExportDownload> {
  const response = await fetch(apiUrl(route), {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({confirm: true}),
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new ApiError(response.status, isRecord(data) && isString(data.error)
      ? data.error : "service_unavailable");
  }
  const disposition = response.headers.get("content-disposition") ?? "";
  const name = /filename="([^"]+)"/.exec(disposition)?.[1] ?? fallbackName;
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url; link.download = name; link.click();
  URL.revokeObjectURL(url);
  // Account exports report size/restorability: past the 12MB import
  // ceiling the full file cannot be re-imported, and the caller must
  // warn and offer the portfolio-only restore file instead of
  // letting the user discover it at restore time.
  const bytes = Number(response.headers.get("x-export-bytes"));
  const restorable = response.headers.get("x-export-restorable");
  return {bytes: Number.isFinite(bytes) && bytes > 0 ? bytes : null,
          restorable: restorable === null ? null : restorable === "true"};
}
export const won = (n: string | null) => n === null ? "—" : "₩" + Number(n).toLocaleString("ko-KR", {maximumFractionDigits: 0});
export const timestamp = (seconds: number) => new Intl.DateTimeFormat("ko-KR", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Seoul",
}).format(seconds * 1000);
