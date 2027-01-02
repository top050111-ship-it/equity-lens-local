import { Download, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { PortfolioReview, HistoricalRisk, IssuerInputs } from "../components/portfolio-review";
import { collectionDiagnosticLines, crossReviewDiagnosticLines,
  sourceNatureLabel, type CollectionStatus, type PortfolioScenarios,
  type ResearchCompany } from "@/lib/data";
import { describe, downloadExport, reasonLabel, timestamp, won } from "./client";

export type Job = {id: string; report_id: string; kind: "summary" | "deep"; status: string; reason: string | null; cancel_requested: boolean; funding?: string};
export type ReportItem = {id: string; created_at: number; as_of: string; position_count: number};
type Finding = {subject: string; claim: string; evidence_ids: string[];
  counterpoint?: string; revisit_when?: string; confidence?: string};
type Stage = {status: string; report?: {summary?: string; findings?: Finding[];
  limitations?: string[]; watchlist?: string[]}};
type Technical = {status: string; indicators?: {rsi_14?: number}; reason?: string;
  warnings?: string[]; price_basis?: string; currency?: string | null;
  as_of?: string | null; data_points?: number;
  signals?: {indicator: string; observation: string}[]};
type DeepData = {
  portfolio?: Stage; macro?: Stage; synthesis?: Stage; technical_analysis?: Record<string, Technical>;
  sources?: {id: string; title: string; provider: string; kind?: string;
    primary?: boolean; content_scope?: string; content?: string;
    observed_at?: string; url?: string}[];
  collection_status?: CollectionStatus;
  research_v2?: {portfolio_review?: unknown;
    collection_status?: CollectionStatus; companies?: ResearchCompany[];
    missing_items?: {symbol?: string; reason: string}[]};
  partial_reasons?: string[]; warnings?: string[]; complete?: boolean;
  synthetic?: boolean;
};
export type SavedReport = {
  id: string; created_at: number;
  snapshot: { basis?: string; holdings_source?: string; warnings?: string[];
    positions: { symbol: string; market: string; currency: string; value_krw: string | null;
      weight_pct: number; price_source: string; price_quality?: string; price_at?: string }[] };
  basic: {as_of: string; valuation_source: string; total_krw: string | null; position_count: number; top_weight_pct: number;
    top_three_weight_pct: number; concentration_hhi: number; synthetic: boolean; scenario: PortfolioScenarios};
  summary: {takeaways: {metric: string; text: string; as_of: string; source_id: string}[]} | null;
  deep: {status: string; report: DeepData} | null;
};
export const DISCLAIMER = "이 보고서와 분석은 정보 제공과 개인 리서치 기록을 위한 것이며, 투자 자문이나 특정 종목의 매수·매도 추천이 아닙니다. 자료가 부족한 부분은 partial(부분 완료)로 표시됩니다.";
export type Capability = {
  account_id: string; role: "admin" | "member"; email: string; synthetic: boolean; deep_allowed: boolean; deep_enabled?: boolean;
  terms_version: string; backup_retention_days: number;
  ai_enabled: boolean; operator_ai_enabled?: boolean;
  byok_ai_enabled?: boolean;
  byok_enabled?: boolean; byok_present?: boolean;
  encryption_enabled?: boolean; oidc_enabled?: boolean;
  quota: {day_jobs: number; month_jobs: number};
  analysis_limits: {deep_symbols: number; summary_calls: number; deep_calls: number};
};

export const activeJob = (job: Job) => ["queued", "running"].includes(job.status);
const statusLabel: Record<string, string> = {
  queued: "대기", running: "실행 중", completed: "완료", ok: "완료", partial: "부분 완료",
  failed: "실패", cancelled: "취소", missing: "자료 없음",
};
const percent = (n: number) => n.toLocaleString("ko-KR", {maximumFractionDigits: 2}) + "%";
type Method = PortfolioScenarios["horizons"][number]["rolling"];

function Distribution({method, reason}: {method: Method; reason: string | null}) {
  if (method.status !== "ok") return <><strong>계산 불가</strong><small>{method.reason || reason || "검증된 이력이 부족합니다."}</small></>;
  return <><strong>중앙값 {percent(method.median * 100)}</strong>
    <small>P10 {percent(method.p10 * 100)} · P90 {percent(method.p90 * 100)}</small>
    <small>과거 구간 중 손실 비율 {percent(method.loss_frequency * 100)} · {method.sample_count.toLocaleString("ko-KR")}구간</small></>;
}

function Scenarios({data}: {data: PortfolioScenarios}) {
  return <section className="card">
    <div className="card-title"><h2>포트폴리오 과거 롤링 시뮬레이션</h2><span className="tag">{data.currency}</span></div>
    <HistoricalRisk rows={data.historical_risk}/>
    <p>공통 월말 관측으로 한 달 간격의 과거 수익률 구간을 계산합니다. 서로 겹치는 구간은 독립 표본이 아닙니다.</p>
    <div className="table-wrap"><table className="scenarios"><thead><tr><th scope="col">기간</th><th scope="col">과거 수익률 분포</th></tr></thead>
      <tbody>{data.horizons.map(row => <tr key={row.months}><th scope="row">{row.months / 12}년
        <small>{row.return_basis === "cumulative" ? "누적" : "연환산"}</small></th>
        <td><Distribution method={row.rolling} reason={data.reason}/></td>
      </tr>)}</tbody></table></div>
    {data.history_start && <p className="muted">공통 관측 {data.history_start}~{data.history_end} · {data.history_months}개월</p>}
    {data.coverage_pct !== null && <p className="muted">확인된 이력 비중 {percent(data.coverage_pct)}</p>}
    <ul className="sources">{[...data.price_sources, ...(data.fx_source ? [data.fx_source] : [])].map(source =>
      <li key={source.symbol}>{source.symbol} · {source.source ?? "출처 미확인"}{source.last_date ? " · " + source.last_date : ""}{source.reason ? " · " + source.reason : ""}</li>)}</ul>
  </section>;
}

function Deep({value}: {value: NonNullable<SavedReport["deep"]>}) {
  const data = value.report;
  const partial = [...(data.partial_reasons ?? []), ...(data.warnings ?? [])]
    .filter((reason, index, all) => reason && all.indexOf(reason) === index);
  return <section className="card">
    <div className="card-title"><h2>심층 분석</h2><span className="tag">{statusLabel[value.status] ?? value.status}</span></div>
    {partial.length > 0 && <div className="alert" role="status">
      <details>
        <summary>{data.complete ? "확인 사항" : "부분 완료 사유 및 수집 참고 사항"} {partial.length}건 보기</summary>
        <ul>{partial.map((reason, index) => <li key={index}>{reason}</li>)}</ul>
      </details>
    </div>}
    {!!collectionDiagnosticLines(data).length && <div>
      <p className="muted">{collectionDiagnosticLines(data)[0]}</p>
      {collectionDiagnosticLines(data).length > 1 && <details>
        <summary>공급처별 수집 진단 보기</summary>
        {collectionDiagnosticLines(data).slice(1).map((line, index) =>
          <p key={index} className="muted">{line}</p>)}
      </details>}
    </div>}
    {!!crossReviewDiagnosticLines(data).length && <div>
      {crossReviewDiagnosticLines(data).map(line =>
        <p key={line} className="muted">{line}</p>)}
    </div>}
    <PortfolioReview raw={data.research_v2?.portfolio_review}/>
    <IssuerInputs companies={data.research_v2?.companies}/>
    <div className="analysis-grid">
      {(["portfolio", "macro", "synthesis"] as const).map((key, index) => <article key={key}>
        <h3>{["기업·포트폴리오", "독립 거시", "종합 리서치"][index]}</h3>
        <p className="muted">{statusLabel[data[key]?.status ?? "missing"]}</p>
        {data[key]?.report?.summary && <p>{data[key].report.summary}</p>}
        {(data[key]?.report?.findings ?? []).map((finding, i) => <div key={i}>
          <strong>{finding.subject}</strong><p>{finding.claim}</p>
          {finding.counterpoint && <p><small>반대 설명 · {finding.counterpoint}</small></p>}
          {finding.revisit_when && <p><small>재검토 조건 · {finding.revisit_when}</small></p>}
          <small>근거 {finding.evidence_ids.join(", ")}</small>
        </div>)}
        {!!data[key]?.report?.limitations?.length && <div>
          <h4>한계</h4>
          <ul>{data[key].report.limitations.map((note, i) => <li key={i}>{note}</li>)}</ul>
        </div>}
        {!!data[key]?.report?.watchlist?.length && <div>
          <h4>확인 사항</h4>
          <ul>{data[key].report.watchlist.map((note, i) => <li key={i}>{note}</li>)}</ul>
        </div>}
      </article>)}
      <article><h3>기술적 분석</h3>
        {Object.entries(data.technical_analysis ?? {}).map(([symbol, row]) => <div key={symbol}>
          <p><strong>{symbol}</strong> · {statusLabel[row.status] ?? "자료 부족"}
          {row.indicators?.rsi_14 != null ? ` · RSI ${row.indicators.rsi_14}` : ""}
          {row.as_of ? ` · 기준 ${row.as_of.slice(0, 10)}` : ""}
          {row.data_points != null ? ` · 관측 ${row.data_points}개` : ""}</p>
          {(row.price_basis || row.currency) &&
            <p className="muted">가격 기준 {row.price_basis ?? "종가(조정 여부 미확인)"}{row.currency ? ` · ${row.currency}` : ""}</p>}
          {row.reason && <p className="muted">사유 · {row.reason}</p>}
          {(row.warnings ?? []).filter(warning => warning !== row.reason)
            .map((warning, i) => <p className="muted" key={i}>경고 · {warning}</p>)}
          {(row.signals ?? []).map((signal, i) =>
            <p key={i}><small>{signal.indicator} · {signal.observation}</small></p>)}
        </div>)}
        <p className="muted">기술적 지표는 과거 가격·거래량에서 관측된 신호일 뿐이며, 매수·매도 추천이 아닙니다.</p>
      </article>
    </div>
    {!!data.sources?.length && <details><summary>근거 자료</summary><ul className="sources">{data.sources.map(source =>
      <li key={source.id}><strong>{source.title}</strong> · {source.provider} · {source.id}
        {source.kind && <> · {sourceNatureLabel({kind: source.kind,
          primary: source.primary, content_scope: source.content_scope,
          provider: source.provider})}</>}
        {source.observed_at && ` · ${source.observed_at.slice(0, 10)}`}
        {source.content && <small>{source.content.slice(0, 280)}</small>}
        {!data.synthetic && source.url?.startsWith("https://") &&
          <a href={source.url} target="_blank" rel="noreferrer">원문 보기</a>}
      </li>)}</ul></details>}
    {!!data.research_v2?.missing_items?.length && <details>
      <summary>확인하지 못한 항목 {data.research_v2.missing_items.length}개</summary>
      <ul className="sources">{data.research_v2.missing_items.map((item, index) =>
        <li key={index}>{item.symbol ? item.symbol + " · " : ""}{item.reason}</li>)}</ul>
    </details>}
  </section>;
}

export function Reports({items, selected, jobs, profile, select, start, cancel, remove}: {
  items: ReportItem[]; selected: SavedReport | null; jobs: Job[]; profile: Capability;
  select(id: string): void;
  start(kind: "summary" | "deep", funding?: "operator" | "byok"): void;
  cancel(id: string): void; remove(): void;
}) {
  const [deleting, setDeleting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");
  const [busy, setBusy] = useState(false);
  const [funding, setFunding] = useState<"operator" | "byok">("operator");
  // BYOK-only deployment: operator lane is closed, default to BYOK.
  const operatorOpen = profile.operator_ai_enabled ?? profile.ai_enabled;
  useEffect(() => {
    if (!operatorOpen && profile.byok_present) setFunding("byok");
  }, [operatorOpen, profile.byok_present]);
  const busyRef = useRef(false);
  // Local duplicate-submit guard for start/cancel/delete clicks;
  // the workspace run() guard is the second line of defence. The ref
  // is the guard itself (state alone lets a same-tick double click
  // through before the re-render disables the button); state only
  // drives the disabled styling.
  const guard = (action: () => void) => { if (busyRef.current) return;
    busyRef.current = true; setBusy(true);
    action(); window.setTimeout(() => {busyRef.current = false; setBusy(false);}, 1500); };
  const selectedJobs = jobs.filter(job => job.report_id === selected?.id);
  const laneOpen = funding === "byok"
    ? (profile.byok_ai_enabled ?? profile.ai_enabled) && profile.byok_present
    : operatorOpen;
  const canStart = Boolean(laneOpen) && profile.quota.day_jobs > 0 && profile.quota.month_jobs > 0;
  if (!selected) return <>
    <div className="heading"><div><h1>저장한 보고서</h1><p>기준일이 고정된 내 리서치 기록입니다.</p></div></div>
    <p className="disclaimer">{DISCLAIMER}</p>
    <section className="card"><h2>보고서 보관함</h2>
      {items.length === 0 ? <p>포트폴리오를 저장한 뒤 기본 보고서를 생성하세요.</p> : <ul className="report-list">
        {items.map(item => <li key={item.id}><div><strong>기본 보고서 · {item.as_of.slice(0, 10)}</strong>
          <small>{item.position_count}종목 · {timestamp(item.created_at)} 저장</small></div>
          <button className="secondary" disabled={busy} onClick={() => guard(() => select(item.id))}>열기</button></li>)}
      </ul>}
    </section>
  </>;
  const base = selected.basic;
  return <>
    <div className="heading"><div><h1>기본 보고서</h1><p>평가 기준 {base.as_of.slice(0, 10)} · {base.valuation_source}{base.synthetic ? " · 합성 연구 자료" : ""}</p></div>
      <div className="actions">
        {!exporting ? <button className="secondary" onClick={() => setExporting(true)}><Download size={16}/> 보고서 내보내기</button>
        : <><span role="alert">보고서 전체가 파일로 내려받아집니다.</span>
          {(["md", "json"] as const).map(fmt => <button key={fmt} className="secondary" disabled={busy}
            onClick={() => guard(() => {void downloadExport(`/reports/${selected.id}/export/${fmt}`,
              `equity-lens-${selected.id}.${fmt}`).then(() => setExporting(false))
              .catch(err => setExportError(describe(err)));})}>{fmt === "md" ? "Markdown" : "JSON"} 확인</button>)}
          <button className="secondary" onClick={() => setExporting(false)}>취소</button></>}
      </div>
    </div>
    <p className="disclaimer">{DISCLAIMER}</p>
    {exportError && <p role="alert" className="alert">{exportError}</p>}
    <section className="metrics" aria-label="평가 요약">
      <div><span>주식 평가액</span><strong>{won(base.total_krw)}</strong><small>{base.total_krw === null ? "비중 입력" : "원화 기준"}</small></div>
      <div><span>보유 종목</span><strong>{base.position_count}</strong><small>입력된 주식·ETF</small></div>
      <div><span>상위 3종목 비중</span><strong>{percent(base.top_three_weight_pct)}</strong><small>최대 종목 {percent(base.top_weight_pct)}</small></div>
      <div><span>집중도 HHI</span><strong>{base.concentration_hhi.toFixed(4)}</strong><small>비중 제곱의 합</small></div>
    </section>
    <section className="card"><h2>포트폴리오 구성</h2>
      <p className="muted">입력 방식 {({priced: "수량·가격", value: "원화 평가액", weight: "비중"} as Record<string, string>)[selected.snapshot.basis ?? ""] ?? "미확인"}
        {selected.snapshot.holdings_source ? ` · 출처 ${selected.snapshot.holdings_source}` : ""}</p>
      {!!selected.snapshot.warnings?.length && <div className="alert" role="status">
        <strong>스냅샷 품질 경고</strong>
        <ul>{selected.snapshot.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
      </div>}
      <div className="table-wrap"><table><thead><tr><th>종목</th><th>거래소</th><th>원화 평가액</th><th>비중</th><th>출처</th><th>가격 품질</th></tr></thead>
        <tbody>{selected.snapshot.positions.map(row => <tr key={row.symbol}><th>{row.symbol}</th><td>{row.market} · {row.currency}</td>
          <td>{won(row.value_krw)}</td><td><strong>{percent(row.weight_pct)}</strong> <progress aria-label={row.symbol + " 비중"} max={100} value={row.weight_pct}/></td>
          <td>{row.price_source}</td>
          <td>{row.price_quality ?? "시각 미확인"}{row.price_at ? ` · ${row.price_at.slice(0, 10)}` : ""}</td></tr>)}</tbody></table></div>
    </section>
    <Scenarios data={base.scenario}/>
    <section className="card"><h2>AI 분석 옵션</h2>
      <p>{profile.ai_enabled ? `남은 요청 오늘 ${profile.quota.day_jobs}회 · 이달 ${profile.quota.month_jobs}회` : "현재 AI 분석이 꺼져 있습니다."}</p>
      {profile.byok_enabled && profile.byok_present && <div className="actions" role="group" aria-label="비용 부담">
        <button type="button" className={funding === "operator" ? "" : "secondary"}
          aria-pressed={funding === "operator"} disabled={!operatorOpen}
          onClick={() => setFunding("operator")}>운영자 비용{operatorOpen ? "" : " (닫힘)"}</button>
        <button type="button" className={funding === "byok" ? "" : "secondary"}
          aria-pressed={funding === "byok"}
          onClick={() => setFunding("byok")}>내 API 키(BYOK)</button>
        {funding === "byok" && <span className="muted">이 작업 비용은 등록한 개인 키로 청구됩니다.</span>}
      </div>}
      <div className="actions">
        <button className="secondary" disabled={busy || !canStart || Boolean(selected.summary) || selectedJobs.some(job => job.kind === "summary" && activeJob(job))}
          onClick={() => guard(() => start("summary", funding))}>소형 모델 요약</button>
        <button disabled={busy || !canStart || !profile.deep_allowed || profile.deep_enabled === false || selected.deep?.status === "completed" || base.position_count > profile.analysis_limits.deep_symbols
                || selectedJobs.some(job => job.kind === "deep" && activeJob(job))}
          onClick={() => guard(() => start("deep", funding))}>심층 분석 실행</button>
      </div>
      <p className="muted">요약 호출 {profile.analysis_limits.summary_calls}회 · 심층 종목 최대 {profile.analysis_limits.deep_symbols}개, 모델 호출 최대 {profile.analysis_limits.deep_calls}회
        {!profile.deep_allowed ? " · 심층 접근 권한 없음"
          : profile.deep_enabled === false ? " · 심층 분석이 아직 열리지 않음" : ""}</p>
      {selectedJobs.length > 0 && <ul className="report-list">{selectedJobs.map(job => <li key={job.id}>
        <div><strong>{job.kind === "summary" ? "소형 모델 요약" : "심층 분석"}{job.funding === "byok" ? " · BYOK" : ""} · {job.cancel_requested && activeJob(job) ? "취소 요청됨" : statusLabel[job.status]}</strong>
          {job.reason && <small>{reasonLabel(job.reason)}</small>}</div>
        {activeJob(job) && <button className="secondary" disabled={busy} onClick={() => guard(() => cancel(job.id))}>작업 취소</button>}
      </li>)}</ul>}
      {selected.summary && <div className="summary">
        <h3>검증된 요약</h3>
        <ul>{selected.summary.takeaways.map(point => <li key={point.metric}>{point.text}<small>{point.as_of} · {point.source_id}</small></li>)}</ul>
      </div>}
    </section>
    {selected.deep && <Deep value={selected.deep}/>}
    <div className="actions footer-actions">
      <button className="secondary" onClick={() => select("")}>보고서 목록</button>
      {!deleting ? <button className="secondary" onClick={() => setDeleting(true)}><Trash2 size={16}/>보고서 삭제</button>
        : <><button className="danger" disabled={busy} onClick={() => guard(() => {setDeleting(false); remove();})}>삭제 확인</button>
          <button className="secondary" onClick={() => setDeleting(false)}>취소</button></>}
    </div>
  </>;
}
