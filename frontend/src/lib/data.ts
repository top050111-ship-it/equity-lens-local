import { z } from "zod";

const short = z.string().max(300);
const prose = z.string().max(10000);
const numericText = z.string().trim().regex(/^[+]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/);
const number = z.union([z.number(), numericText]).transform(Number).pipe(z.number().finite().nonnegative());
const timestamp = z.string().refine(value => Number.isFinite(Date.parse(value)), "올바른 날짜·시각이 필요합니다.")
  .transform(value => new Date(value).toISOString());
const tradingDate = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const rawPositionSchema = z.object({
  symbol: short.min(1), name: short, market: short.default("UNKNOWN"), currency: z.enum(["KRW", "USD"]),
  quantity: number, price: number, price_at: timestamp.nullable().optional(),
  price_quality: short.default("시각 미확인"), price_source: short.default("가져온 자료"),
  price_refresh_status: z.enum(["quote","completed_close","failed"]).optional(),
  value_krw: number, weight_pct: number.optional(),
});
export const positionSchema = z.preprocess(value => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return value;
  const row = value as Record<string, unknown>;
  return { ...row,
    ...(row.value_krw === undefined && row.val_krw !== undefined ? {value_krw: row.val_krw} : {}),
    ...(row.name === undefined && row.symbol !== undefined ? {name: row.symbol} : {}) };
}, rawPositionSchema);
// Hosted report snapshots come in priced/value/weight bases; the
// local model requires quantity, price and a KRW total. A value
// snapshot converts with explicit placeholders (mirroring
// backend/server.py snapshot(), same warning text); a weight-only
// snapshot has no KRW amount to convert and is rejected with the
// reason and the alternative, never a bare schema error.
const VALUE_SNAPSHOT_WARNING =
  "원화 평가액만 있는 스냅샷을 로컬 형식으로 변환했습니다. 수량 1과 가격은 실제 보유 수량·주당 가격이 " +
  "아니라 종목별 원화 평가액을 보존하기 위한 자리표시자입니다(USD 종목의 가격 자리표시자도 원화 평가액입니다). " +
  "실제 수량·가격이 필요하면 수기 입력으로 다시 입력하세요.";
const WEIGHT_SNAPSHOT_REJECTION =
  "비중만 있는 호스팅 스냅샷은 로컬 포트폴리오로 가져올 수 없습니다. 로컬 모델은 종목별 원화 평가액" +
  "(또는 수량·가격과 총액)이 필요해 비중만으로는 평가액을 만들 수 없습니다. 호스팅에서 수량·가격 또는 " +
  "원화 평가액 방식으로 다시 입력해 만든 보고서·내보내기를 가져오거나, 로컬 수기 입력에 직접 입력하세요.";
function convertHostedSnapshot(value: unknown): unknown {
  if (!value || typeof value !== "object" || Array.isArray(value)) return value;
  const snapshot = value as Record<string, unknown>;
  if (!Array.isArray(snapshot.positions) ||
      snapshot.positions.some(row => !row || typeof row !== "object" || Array.isArray(row))) return value;
  const rows = snapshot.positions as Record<string, unknown>[];
  const unpriced = rows.filter(row => row.quantity == null || row.price == null);
  if (!unpriced.length) return value;
  const rowValue = (row: Record<string, unknown>) => row.value_krw ?? row.val_krw;
  if (unpriced.some(row => rowValue(row) == null)) {
    if (snapshot.basis === "weight" || unpriced.some(row => row.weight_pct != null)) {
      throw new Error(WEIGHT_SNAPSHOT_REJECTION);
    }
    throw new Error("종목에 수량·가격도 원화 평가액도 없어 로컬 포트폴리오로 가져올 수 없습니다. " +
      "수량·가격 또는 원화 평가액이 있는 파일을 선택하거나, 로컬 수기 입력에 직접 입력하세요.");
  }
  const warnings = Array.isArray(snapshot.warnings)
    ? snapshot.warnings.filter(warning => typeof warning === "string") : [];
  return { ...snapshot,
    calculated_equity_value_krw: snapshot.calculated_equity_value_krw ??
      rows.reduce((sum, row) => sum + Number(rowValue(row)), 0),
    warnings: warnings.includes(VALUE_SNAPSHOT_WARNING) ? warnings : [...warnings, VALUE_SNAPSHOT_WARNING],
    positions: rows.map(row => row.quantity != null && row.price != null ? row
      : { ...row, quantity: 1, price: rowValue(row), value_krw: rowValue(row),
          price_quality: "수량·가격 미확인", price_source: "원화 평가액 변환" }) };
}
const rawSnapshotSchema = z.object({
  as_of: timestamp, valuation_at: timestamp.optional(), calculated_equity_value_krw: number,
  positions: z.array(positionSchema).max(100), warnings: z.array(prose).max(200).default([]),
  valuation_status: z.enum(["recent_market_quotes","reference_only"]).optional(),
  fx_refresh_status: z.enum(["quote","completed_close","failed"]).optional(),
  fx: z.object({midRate: number, validFrom: timestamp.nullable(), validUntil: timestamp.nullable(), source: short}).optional(),
  stream_status: short.optional(), scope: short.optional(), holdings_source: short.optional(), fallback_reason: prose.optional(), account_checked_at: timestamp.nullable().optional(),
}).superRefine((s, ctx) => {
  const sum = s.positions.reduce((n,p)=>n+p.value_krw,0);
  if(Math.abs(sum-s.calculated_equity_value_krw)>Math.max(1,sum*1e-8)) ctx.addIssue({code:"custom",message:"종목 평가액 합계와 총액이 다릅니다."});
  if(new Set(s.positions.map(p=>p.symbol)).size !== s.positions.length) ctx.addIssue({code:"custom",message:"종목 코드가 중복됩니다."});
}).transform(s => ({...s, positions:s.positions.map(p=>({...p,weight_pct:s.calculated_equity_value_krw ? p.value_krw/s.calculated_equity_value_krw*100 : 0}))}));
export const snapshotSchema = z.preprocess(convertHostedSnapshot, rawSnapshotSchema);
const ids = z.array(short).max(50);
const findingSchema=z.object({subject:short,claim:prose,kind:z.enum(["fact","inference","scenario"]),evidence_ids:ids,confidence:z.enum(["low","medium","high"]),confidence_reason:prose.optional(),counterpoint:prose,revisit_when:prose});
const conflictSchema=z.object({issue:short,portfolio_view:prose,macro_view:prose,assessment:prose,evidence_ids:ids});

/* --- Collection status / cross-review diagnostics (added, backward compatible) --- */
/** Structured collection outcome (backend diagnostics.build_collection_status,
 *  stored top-level and under research_v2; per-company entries under
 *  research_v2.companies[].collection_status).  Older reports omit these
 *  fields, so they are optional everywhere; unknown extra keys pass
 *  through instead of being stripped, but the known fields are typed so
 *  the display path cannot silently drift from the backend contract. */
export const collectionStatusEntrySchema = z.object({
  scope: short, symbol: short.nullable().optional(), provider: short,
  status: z.enum(["success", "partial", "failed"]),
  // Reason/warning carry the original collection warning verbatim,
  // which can be long; no length cap, so a verbose warning cannot
  // make the whole report unparseable.
  reason: z.string(), warning: z.string().nullable().optional(),
  sources: z.number().int().nonnegative().default(0),
}).passthrough();
export type CollectionStatusEntry = z.infer<typeof collectionStatusEntrySchema>;
export const collectionStatusSchema = z.object({
  status: z.enum(["completed", "partial", "failed"]),
  entries: z.array(collectionStatusEntrySchema).max(1000),
  summary: z.object({
    success: z.number().int().nonnegative(),
    partial: z.number().int().nonnegative(),
    failed: z.number().int().nonnegative(),
  }).passthrough().optional(),
  sources: z.number().int().nonnegative().optional(),
}).passthrough();
export type CollectionStatus = z.infer<typeof collectionStatusSchema>;
/** Why a company's cross-review table matched or is empty
 *  (backend research_cross_review.cross_review_diagnostic). */
export const crossReviewDiagnosticSchema = z.object({
  status: z.enum(["ok", "empty"]),
  comparison_count: z.number().int().nonnegative().default(0),
  checked_links: z.number().int().nonnegative().default(0),
  rejected: z.array(z.object({
    link_index: z.number().int().nullable().optional(),
    reason_code: short, reason: prose.optional(),
  }).passthrough()).max(100).default([]),
  empty_reasons: z.array(prose).max(100).default([]),
}).passthrough();
export type CrossReviewDiagnostic = z.infer<typeof crossReviewDiagnosticSchema>;
export const synthesisSelectionAuditEntrySchema = z.object({
  side: z.enum(["portfolio", "macro"]), selected: z.boolean(),
  subject: short.optional(), exclusion_reason: prose.optional(),
  reasons: z.array(prose).max(20).optional(),
}).passthrough();
export type SynthesisSelectionAuditEntry =
  z.infer<typeof synthesisSelectionAuditEntrySchema>;
/** Review audit rows; accepted rows carry the evidence-based confidence
 *  and its reason (backend agents.review_report). */
export const qualityAuditEntrySchema = z.object({
  accepted: z.boolean().optional(),
  confidence: z.enum(["low", "medium", "high"]).optional(),
  confidence_reason: prose.optional(), reason: prose.optional(),
}).passthrough();
export type QualityAuditEntry = z.infer<typeof qualityAuditEntrySchema>;
const issuerInputRow = z.object({text: prose, evidence_ids: ids});
export const issuerInputsSchema = z.object({valuation: issuerInputRow, risk: issuerInputRow});
const researchCompanySchema = z.object({
  symbol: short,
  issuer_inputs: issuerInputsSchema.optional(),
  collection_status: z.array(collectionStatusEntrySchema).max(200).optional(),
  cross_review_diagnostic: crossReviewDiagnosticSchema.optional(),
  synthesis_selection_audit:
    z.array(synthesisSelectionAuditEntrySchema).max(100).optional(),
  quality_audit: z.array(qualityAuditEntrySchema).max(100).optional(),
  macro_audit: z.array(qualityAuditEntrySchema).max(100).optional(),
  status: z.enum(["ok", "failed"]).optional(),
  macro_links: z.array(findingSchema).max(50).optional(),
  macro_status: z.enum(["ok", "failed"]).optional(),
  macro_failure_code: short.optional(),
}).passthrough();
export type ResearchCompany = z.infer<typeof researchCompanySchema>;
export const researchV2Schema = z.object({
  companies: z.array(researchCompanySchema).max(100).optional(),
  collection_status: collectionStatusSchema.optional(),
  quality: z.record(z.unknown()).optional(),
  portfolio_review: z.unknown().optional(),
  missing_items: z.array(z.union([prose, z.object({
    symbol: short.optional(), section: short.optional(), reason: z.string(),
  }).passthrough()])).max(200).optional(),
  link_repair: z.unknown().optional(),
}).passthrough();
export type ResearchV2 = z.infer<typeof researchV2Schema>;

/* --- Section status / diagnostics (added, backward compatible) --- */
/** Per-section completion state. `completed` = all expected content present,
 *  `partial` = some content present but items missing, `failed` = no usable content. */
export const sectionStatusSchema = z.enum(["completed", "partial", "failed"]);
export type SectionStatus = z.infer<typeof sectionStatusSchema>;
export const sectionStatusLabels: Record<SectionStatus, string> = {
  completed: "완료",
  partial: "부분 완료",
  failed: "실패",
};
export function sectionStatusLabel(status: SectionStatus): string {
  return sectionStatusLabels[status] ?? status;
}

/** A single section's diagnostic summary, for display in the console. */
export type SectionDiagnostic = {
  key: string;
  label: string;
  status: SectionStatus;
  reason?: string;
  missing_items: string[];
};

const stageSchema=z.object({
  status:z.enum(["ok","failed"]),
  report:z.object({summary:prose,findings:z.array(findingSchema).max(50),conflicts:z.array(conflictSchema).max(25),watchlist:z.array(prose).max(50),limitations:z.array(prose).max(100)}),
  // Added (all optional / defaulted): finer-grained status than ok/failed,
  // a human-readable reason, and the list of items that could not be produced.
  section_status: sectionStatusSchema.optional(),
  quality_audit: z.array(qualityAuditEntrySchema).max(100).optional(),
  reason: prose.optional(),
  missing_items: z.array(short).max(100).default([]),
});
const safeUrl = z.string().max(2000).url().refine(
  (s) => { const u = new URL(s); return ["https:", "http:"].includes(u.protocol) && !u.username && !u.password; },
  { message: "안전한 출처 주소가 필요합니다." },
);

/* --- Technical analysis (added, backward compatible) --- */
export const TECHNICAL_ANALYSIS_DISCLAIMER =
  "기술적 지표는 과거 가격·거래량에서 관측된 신호일 뿐이며, 매수·매도 추천이 아닙니다. 지표만으로 투자 판단을 내리지 마세요.";

const finiteNumber = z.number().finite().nullable().optional();
const technicalSignalSchema = z.object({
  indicator: short,
  observation: prose,
  condition: prose,
  confidence: z.enum(["low", "medium", "high"]),
  timeframe: short,
});
export const technicalIndicatorsSchema = z.object({
  rsi_14: finiteNumber,
  macd: z.object({ macd: finiteNumber, signal: finiteNumber, histogram: finiteNumber }).optional(),
  ma: z.object({ ma20: finiteNumber, ma50: finiteNumber, ma200: finiteNumber }).optional(),
  bollinger: z.object({ upper: finiteNumber, middle: finiteNumber, lower: finiteNumber, bandwidth: finiteNumber }).optional(),
  volume: z.object({ avg_volume_20: finiteNumber, volume_ratio: finiteNumber }).optional(),
  trend: z.object({
    ma_alignment: short.nullable().optional(),
    price_vs_ma200: short.nullable().optional(),
    trend_label: short.nullable().optional(),
  }).optional(),
  support_resistance: z.object({
    support: finiteNumber, resistance: finiteNumber,
    // Actual window length and that the levels are closing-price extremes.
    window_sessions: z.number().int().nonnegative().optional(),
    basis: short.optional(),
  }).optional(),
});
export const technicalAnalysisSchema = z.object({
  symbol: short.min(1),
  /** Finer status for this ticker; when omitted the UI derives it from the data present. */
  status: sectionStatusSchema.optional(),
  reason: prose.optional(),
  missing_items: z.array(short).max(100).default([]),
  indicators: technicalIndicatorsSchema.optional(),
  signals: z.array(technicalSignalSchema).max(50).default([]),
  as_of: z.union([tradingDate, timestamp]).nullable().optional(),
  data_points: z.number().int().nonnegative().nullable().optional(),
  warnings: z.array(prose).max(100).default([]),
  disclaimer: prose.optional(),
  // Which closes the indicators used (raw vs adjustment-unconfirmed) and
  // in which currency; recorded by the backend, never assumed here.
  price_basis: short.optional(),
  currency: short.nullable().optional(),
});
export type TechnicalSignal = z.infer<typeof technicalSignalSchema>;
export type TechnicalIndicators = z.infer<typeof technicalIndicatorsSchema>;
export type TechnicalAnalysis = z.infer<typeof technicalAnalysisSchema>;

/* --- Price history status (added, backward compatible) --- */
/** Per-symbol price-history collection summary, exactly matching the
 *  fields server.py report() passes through (v3): `status`, `symbol`,
 *  `yahoo_symbol`, `data_points`, `as_of`, `cached`, `attempts`, `reason`,
 *  `source`. Summary only — the price series (dates/closes/volumes) is
 *  never sent to the frontend.
 *
 *  Backend status vocabulary is `ok` / `missing` (price_history.py and
 *  research_runtime._price_history_status_entry); it is NOT the
 *  completed/partial/failed section vocabulary, so it gets its own enum.
 *  `as_of` is a trading-date string ("YYYY-MM-DD", the last date in the
 *  series) or a full timestamp, kept as a plain string so a date-only
 *  value is never turned into an invented time. `reason` also describes when
 *  a fallback source or stored series was used. */
export const priceHistoryStatusSchema = z.object({
  symbol: short.min(1),
  status: z.enum(["ok", "missing"]),
  yahoo_symbol: short.nullable().optional(),
  data_points: z.number().int().nonnegative().default(0),
  as_of: z.string().max(100).nullable().optional(),
  cached: z.boolean().default(false),
  attempts: z.number().int().nonnegative().default(0),
  reason: prose.optional(),
  source: short.optional(),
  currency: short.nullable().optional(),
  price_basis: short.optional(),
  partial_session_excluded: short.optional(),
  complete_through: short.optional(),
  cache_age_seconds: z.number().finite().nonnegative().optional(),
  cache_fetched_at: timestamp.optional(),
  warnings: z.array(prose).max(100).optional(),
});
export type PriceHistoryStatus = z.infer<typeof priceHistoryStatusSchema>;

const symbolEntries = (value: unknown): unknown[] => {
  if (Array.isArray(value)) return value;
  if (!value || typeof value !== "object") return [];
  return Object.entries(value)
    .sort(([left], [right]) => left.localeCompare(right))
    .flatMap(([symbol, entry]) =>
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [{ symbol, ...entry }]
        : []);
};

const missingItemDetailSchema = z.object({
  section: short.optional(), symbol: short.optional(), reason: prose,
  scope: short.optional(), provider: short.optional(),
  field: z.enum(["report", "diagnostics"]).optional(),
  index: z.number().int().min(0).max(199).optional(),
});
const missingItemsSchema = z.preprocess((value) => {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (typeof item === "string") return [item];
    if (typeof item?.reason !== "string") return [];
    return [typeof item.symbol === "string" && item.symbol
      ? `${item.symbol}: ${item.reason}`
      : item.reason];
  }).slice(0, 200).map(item => item.slice(0, 300));
}, z.array(short));

const technicalStatuses: Readonly<Record<string, string>> = {
  ok: "completed", insufficient_data: "failed", missing: "failed",
};

const scenarioCount = z.number().int().nonnegative();
const scenarioMethod = z.discriminatedUnion("status", [
  z.object({
    status: z.literal("ok"), sample_count: scenarioCount, median: z.number().finite(),
    p10: z.number().finite(), p90: z.number().finite(), loss_frequency: z.number().min(0).max(1),
  }),
  z.object({
    status: z.enum(["unavailable", "insufficient_history", "insufficient_windows"]),
    sample_count: scenarioCount, reason: prose.nullable(),
  }),
]);
const scenarioSource = z.object({
  symbol: short, ticker: short, source: short.nullable(), cached: z.boolean(),
  first_date: tradingDate.nullable(), last_date: tradingDate.nullable(), reason: prose.nullable(),
});
const scenarioMonth = z.string().regex(/^\d{4}-\d{2}$/).nullable();
const pct = z.number().finite().min(0).max(100);
const change = z.number().finite();
const month = scenarioMonth.unwrap();
const historicalRiskSchema = z.array(z.object({
  months: z.number().int().positive(), start: month, end: month,
  cumulative_return: change, annualized_volatility: change.nonnegative().nullable(),
  max_drawdown: change.min(-1).max(0), peak_month: scenarioMonth, trough_month: scenarioMonth,
  drawdown: z.object({
    recovery_month: scenarioMonth,
    holdings: z.array(z.object({
      symbol: short, peak_weight: change.min(0).max(1), krw_return: change.min(-1), contribution: change,
    })).min(1).max(100),
  }).optional().catch(undefined),
  worst_month: month, worst_month_return: change, local_contribution: change,
  fx_contribution: change, interaction_contribution: change,
  holdings: z.array(z.object({
    symbol: short, currency: z.enum(["USD","KRW"]), weight: change.min(0).max(1),
    local_return: change, fx_return: change, krw_return: change, contribution: change,
  })).min(1).max(100),
})).max(7);

export const portfolioReviewSchema = z.discriminatedUnion("status", [
  z.object({status:z.literal("unavailable"), reason:prose}),
  z.object({
    status:z.literal("ok"), basis:z.enum(["priced","value","weight"]), as_of:timestamp,
    top_three_pct:pct, usd_pct:pct, hhi:change.positive().max(1), effective_holdings:change.positive(),
    coverage_pct:z.object({issuer:pct, macro_link:pct, both:pct, technical:pct}),
    holdings:z.array(z.object({
      symbol:short, currency:z.enum(["USD","KRW"]), weight_pct:pct, isolated_loss_pct:change.min(-10).max(0),
      issuer:z.boolean(), macro_link:z.boolean(), technical:z.boolean(),
      monitor:z.object({text:prose, evidence_ids:ids}).nullable(),
    })).min(1).max(100),
    topic_gaps:z.array(z.object({label:short, eligible_pct:pct, gap_pct:pct})).max(20),
    usd_shocks:z.array(z.object({price_pct:change, fx_pct:change, portfolio_pct:change})).max(10),
    notes:z.array(prose).max(20),
  }),
]);

const portfolioScenariosSchema = z.object({
  historical_risk: historicalRiskSchema.optional().catch(undefined),
  version: z.union([z.literal(1), z.literal(2)]),
  status: z.enum(["completed", "partial", "unavailable", "disabled", "pending"]),
  reason: prose.nullable(), currency: short,
  snapshot_as_of: timestamp.nullable(), valuation_at: timestamp.nullable(), report_as_of: timestamp.nullable(),
  coverage_pct: z.number().min(0).max(100).nullable(), coverage_scope: short,
  last_completed_month: scenarioMonth, history_months: scenarioCount,
  history_start: scenarioMonth, history_end: scenarioMonth, history_limit: prose.nullable(),
  price_sources: z.array(scenarioSource).max(100), fx_source: scenarioSource.nullable(),
  settings: z.object({
    min_rolling_windows: scenarioCount, month_end_lag_days: scenarioCount,
    yahoo_fx_date_policy: short.optional(),
  }),
  assumptions: z.array(prose).max(12),
  horizons: z.array(z.object({
    months: z.union([z.literal(12), z.literal(60), z.literal(120)]),
    return_basis: z.enum(["cumulative", "cagr"]), rolling: scenarioMethod,
  })).length(3),
}).transform(data => data.version === 1 ? {...data, assumptions: []} : data);
export type PortfolioScenarios = z.infer<typeof portfolioScenariosSchema>;

export const reportSchema=z.object({
  created_at:timestamp,complete:z.boolean(),portfolio:stageSchema,macro:stageSchema,synthesis:stageSchema,
  sources:z.array(z.object({id:short,provider:short,title:short,content:prose,url:safeUrl,kind:short,primary:z.boolean().optional(),content_scope:prose.optional(),observed_at:z.union([timestamp,z.number().finite(),z.null()]).optional(),retrieved_at:timestamp.optional(),quality:short.optional()}).passthrough()).max(3000),
  warnings: z.preprocess(value => Array.isArray(value)
    ? value.filter((warning): warning is string => typeof warning === "string").slice(0, 300)
      .map(warning => warning.slice(0, 10000))
    : [], z.array(prose)),
  research_v2:researchV2Schema.optional(), collection_status:collectionStatusSchema.optional(), model:z.record(z.unknown()).optional(), portfolio_context:z.record(z.unknown()).optional(), run_id:short.optional(),
  portfolio_scenarios: portfolioScenariosSchema.optional().catch(undefined),
  technical_analysis: z.preprocess((value) =>
    symbolEntries(value).flatMap(entry => {
      if (!entry || typeof entry !== "object") return [];
      const row = entry as Record<string, unknown>;
      const status = typeof row.status === "string" ? technicalStatuses[row.status] ?? row.status : row.status;
      const parsed = technicalAnalysisSchema.safeParse({ ...row, status });
      return parsed.success ? [parsed.data] : [];
    }).slice(0, 100), z.array(technicalAnalysisSchema)),
  price_history_status: z.preprocess((value) =>
    symbolEntries(value).flatMap(entry => {
      const parsed = priceHistoryStatusSchema.safeParse(entry);
      return parsed.success ? [parsed.data] : [];
    }).slice(0, 100), z.array(priceHistoryStatusSchema)),
  missing_items: missingItemsSchema,
  missing_items_detail: z.array(missingItemDetailSchema).max(600).optional(),
  checklist_items: z.array(missingItemDetailSchema).max(1200).optional().catch(undefined),
  partial_reasons: z.preprocess(value => Array.isArray(value)
    ? value.filter((reason): reason is string => typeof reason === "string").slice(0, 100)
      .map(reason => reason.slice(0, 10000))
    : [], z.array(prose)),
  preliminary: z.boolean().optional().catch(undefined),
  usage: z.object({
    backend: short.optional(),
    requested_models: z.array(short).max(20).default([]),
    response_models: z.array(short).max(20).default([]),
    model_name_confirmed: z.boolean().optional(),
    calls: z.number().int().nonnegative(),
    failed_calls: z.number().int().nonnegative().default(0),
    input_tokens: z.number().int().nonnegative().nullable().optional(),
    output_tokens: z.number().int().nonnegative().nullable().optional(),
    provider_cost_usd: z.string().max(100).nullable().optional(),
    accounted_cost_usd: z.string().max(100).nullable().optional(),
    unpriced_calls: z.number().int().nonnegative().default(0),
    calls_with_token_counts: z.number().int().nonnegative().optional(),
    reported_input_tokens: z.number().int().nonnegative().optional(),
    reported_output_tokens: z.number().int().nonnegative().optional(),
  }).optional().catch(undefined),
  section_status: z.record(z.object({status: sectionStatusSchema, reason: prose.optional()}).passthrough())
    .optional().catch(undefined),
  diagnostics: z.object({
    missing_items: missingItemsSchema,
    section_status: z.record(z.object({status: sectionStatusSchema, reason: prose.optional()}).passthrough())
      .optional().catch(undefined),
    collection_status: collectionStatusSchema.optional(),
    pipeline_error: short.optional(),
    notes: z.array(prose).max(100).catch([]).default([]),
  }).optional().catch(undefined),
}).superRefine((r,ctx)=>{
 const valid=new Set(r.sources.map(s=>s.id));
 if(valid.size!==r.sources.length) ctx.addIssue({code:"custom",message:"출처 ID가 중복됩니다."});
 for(const stage of [r.portfolio,r.macro,r.synthesis]) for(const f of [...stage.report.findings,...stage.report.conflicts]) if(!f.evidence_ids.length || f.evidence_ids.some(id=>!valid.has(id))) ctx.addIssue({code:"custom",message:"주장에 연결된 출처를 찾을 수 없습니다."});
 // Same gate as the backend: macro_status "ok" requires verified
 // links, attempted-empty requires none, and every company stage
 // must itself be ok.
 const linksFinished=(r.research_v2?.companies?.length ?? 0)>0 && r.research_v2!.companies!.every(c=>(c.macro_status==="ok" && (c.macro_links?.length ?? 0)>0) || (c.macro_failure_code==="EMPTY_SYNTHESIS" && !(c.macro_links?.length)));
 const companiesOk=(r.research_v2?.companies ?? []).every(c=>c.status==="ok");
 if((r.research_v2?.companies ?? []).some(c=>c.macro_status==="ok" && !(c.macro_links?.length))) ctx.addIssue({code:"custom",message:"완료 상태가 일치하지 않습니다."});
 if(r.complete && (!companiesOk || [r.portfolio,r.macro].some(s=>s.status!=="ok" || !s.report.findings.length) || (!linksFinished && (r.synthesis.status!=="ok" || !r.synthesis.report.findings.length)))) ctx.addIssue({code:"custom",message:"완료 상태가 일치하지 않습니다."});
});
export const packetSchema=z.object({snapshot:snapshotSchema.optional(),report:reportSchema.optional()}).refine(d=>d.snapshot||d.report,"포트폴리오 또는 보고서가 필요합니다.");

/** Validate and normalise a browser import without discarding the
 * missing-item section type used to determine report completeness. */
export function prepareImportPacket(raw: unknown) {
  const clean = packetSchema.parse(raw);
  if (!clean.report || !raw || typeof raw !== "object") return clean;
  const source = (raw as {report?: unknown}).report;
  if (!source || typeof source !== "object") return clean;
  const original = source as {missing_items?: unknown; price_history_status?: unknown; technical_analysis?: unknown; warnings?: unknown;
    section_status?: unknown; diagnostics?: {missing_items?: unknown;
      collection_status?: unknown; section_status?: unknown; pipeline_error?: unknown}};
  if ((original.diagnostics?.collection_status != null && !clean.report.diagnostics?.collection_status)
      || (original.diagnostics?.section_status != null && !clean.report.diagnostics?.section_status)
      || (original.diagnostics?.pipeline_error != null && clean.report.diagnostics?.pipeline_error == null)
      || (original.section_status != null && !clean.report.section_status)) {
    throw new Error("수집·분석 진단 형식을 확인해 주세요.");
  }
  for (const [value, count, label] of [
    [original.price_history_status, clean.report.price_history_status.length, "가격 이력"],
    [original.technical_analysis, clean.report.technical_analysis.length, "기술적 분석"],
  ] as const) {
    if (value != null && (typeof value !== "object" ||
        (Array.isArray(value) ? value.length : Object.keys(value).length) !== count
        || (!Array.isArray(value) && Object.entries(value).some(([symbol, entry]) =>
            entry && typeof entry === "object" && "symbol" in entry
            && entry.symbol != null && entry.symbol !== symbol)))) {
      throw new Error(label + " 진단 형식 또는 종목 수를 확인해 주세요.");
    }
  }
  if (original.warnings != null && (!Array.isArray(original.warnings)
      || original.warnings.length > 300
      || original.warnings.some(value => typeof value !== "string" || value.length > 10000))) {
    throw new Error("수집 경고는 최대 300개, 각 10,000자까지 가져올 수 있습니다.");
  }
  const details = [...(clean.report.missing_items_detail ?? [])];
  const seen = new Set(details.map(row => JSON.stringify(row)));
  for (const [field, group] of [["report", original.missing_items],
    ["diagnostics", original.diagnostics?.missing_items]] as const) {
    // Bind categories to the display index, not text. A same-label
    // legacy string in a different slot must never inherit "coverage".
    let index = 0;
    if (group != null && (!Array.isArray(group) || group.length > 200)) {
      throw new Error("누락 진단은 목록별 최대 200개까지 가져올 수 있습니다.");
    }
    for (const item of Array.isArray(group) ? group : []) {
      const detail = missingItemDetailSchema.safeParse(item);
      if (typeof item !== "string" && !detail.success) {
        throw new Error("누락 진단 항목 형식을 확인해 주세요.");
      }
      if (detail.success) {
        const row = {...detail.data, field, index};
        const key = JSON.stringify(row);
        if (!seen.has(key)) {seen.add(key); details.push(row);}
      }
      // The display schema trims strings to 300 characters. If the
      // original was longer, explicitly keep its unknown category
      // instead of allowing the trimmed text to match a stale companion.
      if (typeof item === "string" && item.length > 300) {
        const row = {reason:item.slice(0,10000), field, index};
        const key = JSON.stringify(row);
        if (!seen.has(key)) {seen.add(key); details.push(row);}
      }
      index++;
    }
  }
  if (details.length > 600) throw new Error("구조화된 누락 진단 항목 수를 확인해 주세요.");
  if (details.length) clean.report.missing_items_detail = details;
  return clean;
}
export type Snapshot=z.infer<typeof snapshotSchema>;
export type ResearchReport=z.infer<typeof reportSchema>;
export const researchRoles = ["portfolio", "macro", "synthesis"] as const;
export const agentRoles = [...researchRoles, "technical_analysis"] as const;
type ResearchRole = typeof researchRoles[number];
export type Role = typeof agentRoles[number];
export type Job={id:string,status:string,created_at:string,updated_at:string,error:string|null,technical_error?:string};
export type Workspace={revision?:string|null;snapshot:Snapshot|null,report:ResearchReport|null,updated_at:string|null,heartbeat:string|null,worker_status:string|null,has_token:boolean,job:Job|null};
export const blankWorkspace:Workspace={snapshot:null,report:null,updated_at:null,heartbeat:null,worker_status:null,has_token:false,job:null};
export const labels: Record<Role, {name: string; sub: string; number: string; tab: string}> = {
  portfolio: {name: "포트폴리오 분석가", sub: "기업 · 뉴스 · 집중 위험", number: "01", tab: "기업·포트폴리오"},
  macro: {name: "글로벌 거시 분석가", sub: "금리 · 경기 · 환율", number: "02", tab: "거시경제"},
  synthesis: {name: "종합 리서치 편집자", sub: "충돌 검토 · 종합 판단", number: "03", tab: "종합 판단"},
  technical_analysis: {name: "기술적 분석 에이전트", sub: "이동평균 · 모멘텀 · 거래량", number: "04", tab: "기술적 분석"},
};
export function formattedAt(value?:string|null){return value?new Intl.DateTimeFormat("ko-KR",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",timeZone:"Asia/Seoul",hour12:false}).format(new Date(value))+" KST":"기록 없음";}
export function formatPriceHistoryDate(value: string): string {
  return value.includes("T") ? formattedAt(value) : value;
}
export function won(value:number){return "₩"+Math.round(value).toLocaleString("ko-KR");}

/* --- Diagnostics helpers (added) --- */

/** Derive one stage's display status, preferring the backend's explicit
 *  `section_status` and falling back to the legacy ok/failed + missing items. */
export function stageDiagnostic(
  key: ResearchRole,
  stage: ResearchReport[ResearchRole],
): SectionDiagnostic {
  const status: SectionStatus =
    stage.section_status ??
    (stage.status === "ok"
      ? (stage.missing_items?.length ? "partial" : "completed")
      : "failed");
  return {
    key,
    label: labels[key].name,
    status,
    reason: stage.reason,
    missing_items: stage.missing_items ?? [],
  };
}

/** Aggregate the technical-analysis entries into one diagnostic row.
 *  Returns null when the report carries no technical analysis at all. */
export function technicalAnalysisDiagnostic(
  report: ResearchReport,
): SectionDiagnostic | null {
  const items = report.technical_analysis ?? [];
  const stage = report.section_status?.technical_analysis;
  if (!items.length && !stage) return null;
  const statuses = items.map((t) => t.status ?? (t.indicators ? "partial" : "failed"));
  const inferredStatus: SectionStatus = statuses.every((s) => s === "completed")
    ? "completed"
    : statuses.every((s) => s === "failed")
      ? "failed"
      : "partial";
  return {
    key: "technical_analysis",
    label: labels.technical_analysis.name,
    status: stage?.status ?? inferredStatus,
    reason: stage?.reason ?? items.map((t) => t.reason).find(Boolean),
    missing_items: [...new Set(items.flatMap((t) => t.missing_items ?? []))],
  };
}

/** Aggregate the price-history entries into one diagnostic row.
 *  Returns null when the report carries no price-history status at all. */
export function priceHistoryDiagnostic(
  report: ResearchReport,
): SectionDiagnostic | null {
  const items = report.price_history_status ?? [];
  if (!items.length) return null;
  const missing = items.filter((p) => p.status !== "ok");
  const status: SectionStatus =
    missing.length === 0
      ? "completed"
      : missing.length === items.length
        ? "failed"
        : "partial";
  return {
    key: "price_history",
    label: "가격 이력",
    status,
    reason: missing.map((p) => p.reason).find(Boolean),
    missing_items: missing.map((p) =>
      p.reason ? `${p.symbol}: ${p.reason}` : p.symbol,
    ),
  };
}

/** Structural minimum the diagnostic line helpers need, so both the
 *  local report and the hosted deep report can render them. */
export type CollectionDiagnosticSource = {
  collection_status?: CollectionStatus;
  research_v2?: {
    collection_status?: CollectionStatus;
    companies?: ResearchCompany[];
  };
};

/** Collection outcome lines for display: the verdict with entry counts,
 *  then every partial/failed entry with its reason.  Empty when the
 *  report predates structured collection status. */
export function collectionDiagnosticLines(
  report: CollectionDiagnosticSource,
): string[] {
  const collection = report.collection_status ??
    report.research_v2?.collection_status;
  if (!collection) return [];
  const count = (status: CollectionStatusEntry["status"]) =>
    collection.summary?.[status] ??
    collection.entries.filter(entry => entry.status === status).length;
  const verdict = {completed: "완료", partial: "부분 완료", failed: "실패"}[collection.status];
  const lines = [
    `수집 상태 ${verdict} · 성공 ${count("success")} · 부분 ${count("partial")} · 실패 ${count("failed")}` +
    (collection.sources != null ? ` · 출처 ${collection.sources}개` : ""),
  ];
  for (const entry of collection.entries) {
    if (entry.status === "success") continue;
    const label = entry.status === "partial" ? "부분" : "실패";
    lines.push(`${entry.symbol ? entry.symbol + " · " : ""}${entry.provider} ${label}: ${entry.reason}`);
  }
  return lines;
}

/** Per-company cross-review outcome lines: how many comparisons matched,
 *  or why the table is empty, plus synthesis-selection exclusions. */
export function crossReviewDiagnosticLines(
  report: CollectionDiagnosticSource,
): string[] {
  const lines: string[] = [];
  for (const company of report.research_v2?.companies ?? []) {
    const diagnostic = company.cross_review_diagnostic;
    if (diagnostic) {
      lines.push(
        `${company.symbol} 기업·거시 대조 ` +
        (diagnostic.status === "ok"
          ? `${diagnostic.comparison_count}건`
          : "없음") +
        (diagnostic.empty_reasons.length
          ? ` · ${diagnostic.empty_reasons.join(" ")}` : ""));
    }
    const excluded = (company.synthesis_selection_audit ?? [])
      .filter(entry => !entry.selected && entry.exclusion_reason);
    if (excluded.length) {
      lines.push(
        `${company.symbol} 종합 근거 선택 제외 ${excluded.length}건: ` +
        excluded.map(entry => entry.exclusion_reason).join(" · "));
    }
  }
  return lines;
}

/** Plain label for what a cited source actually is, incl. primary
 *  status.  Mirrors backend research_render.source_nature wording; the
 *  frontend contracts pin these labels so the two cannot drift apart
 *  silently. */
export function sourceNatureLabel(source: {
  kind: string; primary?: boolean; content_scope?: string; source_kind?: string;
  provider?: string;
}): string {
  const scope = source.content_scope ?? "";
  // A user-supplied URL excerpt is never official primary material,
  // even when its kind is filing_excerpt and primary is true; this
  // mirrors backend research_render.source_nature, including its
  // branch order (index/title-only scopes win over the user label).
  const userSupplied = (source.provider ?? "").includes("사용자 지정");
  const primary = userSupplied ? "primary 미확인(사용자 지정 URL)"
    : source.primary === true ? "primary"
    : source.primary === false ? "non-primary" : "primary 미표시";
  let label: string;
  if (source.kind === "filing_index" || scope.includes("접수 사실만")) {
    label = "공식 공시 접수 목록(제목·접수 사실만, 본문 아님)";
  } else if (source.kind === "news" || scope.includes("제목·요약")) {
    label = "보도·RSS 제목 요약(원문 미확인)";
  } else if (userSupplied) {
    label = "사용자 지정 URL 발췌(공식 여부 미확인)";
  } else if (source.kind === "filing_excerpt") {
    label = "공식 공시·회사 발표 본문 발췌";
  } else if (source.kind === "fund_document") {
    label = "공식 상품 문서";
  } else if (source.kind === "financial" && source.primary === true && (source.source_kind === "official_interim_table" || scope.includes("공식 6-K 미감사 연결 중간재무표"))) {
    label = "공식 공시 중간재무표 수치";
  } else if (source.kind === "financial") {
    label = "공식 재무 API 수치";
  } else if (source.kind === "financial_summary") {
    label = "공식 재무 재배열 요약";
  } else if (source.kind === "calculation") {
    label = "코드 계산(공식 발표 지표 아님)";
  } else if (source.kind === "indicator") {
    label = "공식 지표 시계열";
  } else if (source.kind === "quote") {
    label = "시세 관측";
  } else {
    label = "출처 성격 미확인";
  }
  return `${label} · ${primary}`;
}

/** All per-section diagnostics for a report, in display order:
 *  portfolio / macro / synthesis, then technical analysis and price
 *  history when present. */
export function sectionDiagnostics(report: ResearchReport): SectionDiagnostic[] {
  const rows: SectionDiagnostic[] = researchRoles.map(
    (key) => stageDiagnostic(key, report[key]),
  );
  const ta = technicalAnalysisDiagnostic(report);
  if (ta) rows.push(ta);
  const ph = priceHistoryDiagnostic(report);
  if (ph) rows.push(ph);
  return rows;
}

export function mainReportComplete(report: ResearchReport): boolean {
  // The headline must not hide partial reasons: a preliminary save, any
  // partial reason, or a non-completed section (technical analysis and
  // price history included) means the report is not complete, even when
  // an older saved report claims complete=true.
  if (!report.complete || report.preliminary || report.partial_reasons.length) return false;
  // A partial/failed structured collection is not complete either,
  // even in an older saved report that stored complete=true.
  const collections = [report.collection_status, report.research_v2?.collection_status,
    report.diagnostics?.collection_status];
  if (collections.some(collection => collection && collection.status !== "completed")) return false;
  if (report.diagnostics?.pipeline_error) return false;
  for (const sections of [report.section_status, report.research_v2?.section_status,
    report.diagnostics?.section_status]) {
    if (sections && typeof sections === "object" &&
        Object.values(sections).some(section => section && typeof section === "object" &&
          "status" in section && section.status !== "completed")) return false;
  }
  if (report.missing_items_detail?.some(item => item.section !== "coverage" && !!item.reason)) return false;
  // A synthesis aggregate with no findings is complete only when
  // every company's link stage finished: verified links, or
  // attempted-empty (EMPTY_SYNTHESIS, model+review ran, no link).
  const companies = report.research_v2?.companies ?? [];
  const linksFinished = companies.length > 0 && companies.every(company =>
    (company.macro_status === "ok" && (company.macro_links?.length ?? 0) > 0) ||
    (company.macro_failure_code === "EMPTY_SYNTHESIS" &&
     !(company.macro_links?.length)));
  const companiesOk = companies.every(company => company.status === "ok");
  return companiesOk &&
    sectionDiagnostics(report).every(row => row.status === "completed") &&
    (["portfolio", "macro"] as const).every(key =>
      report[key].status === "ok" && report[key].report.findings.length > 0) &&
    (linksFinished ||
     (report.synthesis.status === "ok" &&
      report.synthesis.report.findings.length > 0));
}

export function reportHeadline(report: ResearchReport): string {
  if (report.preliminary) return "부분 완료 · 기술적 분석 진행 중";
  if (mainReportComplete(report)) return "보고서 완료";
  return researchRoles.every(key => report[key].status === "failed") ? "분석 실패" : "부분 완료";
}

/** Usage lines for display; unmeasured cost/tokens are never shown as 0. */
export function usageLines(report: ResearchReport): string[] {
  const usage = report.usage;
  if (!usage || !usage.calls) return ["모델 호출 기록이 없어 사용량을 측정할 수 없습니다 (미측정)."];
  const model = usage.response_models.length
    ? usage.response_models.join(", ") + " (응답 기준 실제 모델)"
    : usage.requested_models.length
      ? usage.requested_models.join(", ") + " (요청 모델명; 실제 응답 모델명 미확인)"
      : "미확인";
  const tokens = (value?: number | null) => value == null ? "미측정" : value.toLocaleString("ko-KR");
  const lines = [
    `백엔드 ${usage.backend ?? "미확인"} · 모델 ${model}`,
    `호출 ${usage.calls}건 (실패 ${usage.failed_calls}건) · 입력 토큰 ${tokens(usage.input_tokens)} · 출력 토큰 ${tokens(usage.output_tokens)}`,
  ];
  if (usage.provider_cost_usd != null) {
    lines.push(`제공자 비용 $${usage.provider_cost_usd}` +
      (usage.backend === "ollama" ? " (로컬 실행, 제공자 요금 없음)" : " (표준 단가×보고 사용량 추정)"));
  } else if (usage.accounted_cost_usd != null) {
    lines.push(`비용 미측정: 가격 확인된 호출 합계 $${usage.accounted_cost_usd}, 미가격 호출 ${usage.unpriced_calls}건은 포함되지 않음`);
  } else {
    lines.push(`비용 미측정 (미가격 호출 ${usage.unpriced_calls}건; 0으로 간주하지 않음)`);
  }
  return lines;
}

export function researchMissingItems(report: ResearchReport): string[] {
  const coverageSlots = new Map((report.missing_items_detail ?? [])
    .filter(item => item.section === "coverage" && item.field && item.index != null)
    .map(item => [`${item.field}:${item.index}`,
      (item.symbol ? `${item.symbol}: ${item.reason}` : item.reason).slice(0, 300)]));
  const items = [
    ...(report.partial_reasons ?? []),
    ...report.missing_items.filter((item, index) => coverageSlots.get(`report:${index}`) !== item),
    ...(report.diagnostics?.missing_items ?? [])
      .filter((item, index) => coverageSlots.get(`diagnostics:${index}`) !== item),
    ...researchRoles.flatMap(key => report[key].missing_items),
  ];
  return [...new Set(items)];
}

/** Group repeated diagnostics for display; keep every original reason available. */
export function groupPartialReasons(reasons: string[]): {key: string; label: string; reasons: string[]}[] {
  const groups = [
    {key: "prices", label: "시세·가격", reasons: [] as string[]},
    {key: "fx", label: "환율", reasons: [] as string[]},
    {key: "news", label: "뉴스", reasons: [] as string[]},
    {key: "macro", label: "거시 지표", reasons: [] as string[]},
    {key: "analysis", label: "분석", reasons: [] as string[]},
    {key: "other", label: "기타", reasons: [] as string[]},
  ];
  const byKey = Object.fromEntries(groups.map(group => [group.key, group]));
  for (const reason of new Set(reasons)) {
    const key = /KRW=X|USD\/KRW|환율/.test(reason) ? "fx" :
      /^\^[A-Z][A-Z0-9.-]*:/.test(reason) ? "macro" :
      /Yahoo RSS 뉴스 실패|뉴스/.test(reason) ? "news" :
      /Codex 사용량|기업 분석 실패|거시 연결 실패|모델 호출/.test(reason) ? "analysis" :
      /시세|가격|일봉|Yahoo 공급처|Nasdaq|네이버 대체/.test(reason) ? "prices" : "other";
    byKey[key].reasons.push(reason);
  }
  return groups.filter(group => group.reasons.length);
}

/** Find one ticker's technical analysis, or undefined when absent. */
export function getTechnicalAnalysis(
  report: ResearchReport | null | undefined,
  symbol: string,
): TechnicalAnalysis | undefined {
  return report?.technical_analysis?.find((t) => t.symbol === symbol);
}

/** Find one ticker's price-history status, or undefined when absent. */
export function getPriceHistoryStatus(
  report: ResearchReport | null | undefined,
  symbol: string,
): PriceHistoryStatus | undefined {
  return report?.price_history_status?.find((p) => p.symbol === symbol);
}
