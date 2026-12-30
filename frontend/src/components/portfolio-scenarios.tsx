import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { PortfolioScenarios } from "@/lib/data";

const percent = new Intl.NumberFormat("ko-KR", {
  style: "percent",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});
const count = new Intl.NumberFormat("ko-KR");
const reportTime = new Intl.DateTimeFormat("ko-KR", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Seoul",
});
const asOf = (value: string | null) => value ? reportTime.format(new Date(value)) : "미확인";
type Method = PortfolioScenarios["horizons"][number]["rolling"];
type Source = PortfolioScenarios["price_sources"][number];

function Distribution({ method, status, rolling = false }: {
  method: Method;
  status: PortfolioScenarios["status"];
  rolling?: boolean;
}) {
  if (method.status !== "ok") {
    const label = method.status === "insufficient_history" ? "이력 부족"
      : method.status === "insufficient_windows" ? "표본 부족"
        : status === "pending" ? "조회 중" : status === "disabled" ? "꺼짐" : "계산 불가";
    return <><strong>{label}</strong>{method.reason && <p className="text-xs text-slate-600">{method.reason}</p>}</>;
  }
  return <>
    <dl className="grid grid-cols-3 gap-x-2 tabular-nums">
      <div><dt className="text-xs text-slate-600">P10</dt><dd>{percent.format(method.p10)}</dd></div>
      <div><dt className="text-xs text-slate-600">중앙값</dt><dd className="font-semibold">{percent.format(method.median)}</dd></div>
      <div><dt className="text-xs text-slate-600">P90</dt><dd>{percent.format(method.p90)}</dd></div>
    </dl>
    <p className="mt-2 text-xs text-slate-600">
      {rolling ? "과거 구간 중 손실 비율" : "모델 경로 중 손실 비율"} {percent.format(method.loss_frequency)}
      {" · "}{count.format(method.sample_count)}{rolling ? "구간" : "경로"}
    </p>
    {method.note && <p className="mt-1 text-xs text-slate-600">{method.note}</p>}
  </>;
}

function SourceNote({ source, label }: { source: Source; label: string }) {
  return <li>
    {label} {source.symbol} ({source.ticker}) · {source.source ?? "출처 미확인"}
    {source.first_date && ` · 월말 관측 ${source.first_date}~${source.last_date}`}
    {source.cached && " · 캐시"}{source.reason && ` · ${source.reason}`}
  </li>;
}

export function PortfolioScenariosSection({ data }: { data: PortfolioScenarios }) {
  return <section aria-labelledby="portfolio-scenarios-heading" className="mt-6 mb-6 rounded-xl border p-4">
    <h3 id="portfolio-scenarios-heading" className="mb-3 text-base font-semibold">포트폴리오 수익률 시나리오</h3>
    <Table className="min-w-[27rem]">
      <TableHeader><TableRow>
        <TableHead scope="col">기간</TableHead>
        <TableHead scope="col">과거 롤링</TableHead>
        <TableHead scope="col">몬테카를로</TableHead>
      </TableRow></TableHeader>
      <TableBody>{data.horizons.map(row => <TableRow key={row.months}>
        <TableHead scope="row" className="align-top py-2">
          {row.months / 12}년
          <span className="block text-xs font-normal text-slate-600">{row.return_basis === "cumulative" ? "누적" : "연환산(CAGR)"}</span>
        </TableHead>
        <TableCell className="w-[42%] whitespace-normal align-top"><Distribution method={row.rolling} status={data.status} rolling/></TableCell>
        <TableCell className="w-[42%] whitespace-normal align-top"><Distribution method={row.monte_carlo} status={data.status}/></TableCell>
      </TableRow>)}</TableBody>
    </Table>
    <div className="mt-3 space-y-2 text-xs leading-relaxed text-slate-600">
      {data.reason && <p className="font-medium text-slate-800">{data.reason}</p>}
      <p>P10과 P90은 하위·상위 10% 경계입니다. 손실 비율은 각 기간 말 평가액 기준입니다.</p>
      <p>보유 기준 {asOf(data.snapshot_as_of)} · 평가 계산 시각 {asOf(data.valuation_at)}
        {" · "}보고서 기준 {asOf(data.report_as_of)} (KST) · 기준 통화 {data.currency}</p>
      <p>커버리지 {data.coverage_pct === null ? "미확인" : percent.format(data.coverage_pct / 100)}
        {" "}({data.coverage_scope} 대비 최근 완료월 수익률 확인 비중).
        {" "}스냅샷 밖 현금과 기타 자산의 비중은 확인할 수 없습니다. 일별 기술 지표 산출과 별개로 조정종가 또는 월말 환율이 부족하면 시나리오는 계산하지 않습니다.</p>
      <p>마지막 완료월 {data.last_completed_month ?? "미확인"} (UTC).
        {" "}월말 직전 {data.settings.month_end_lag_days}일 이내 마지막 가격·환율 관측 사용.
        {data.history_start && ` 공통 월말 관측 ${data.history_start}~${data.history_end} · 월수익률 ${data.history_months}개월.`}</p>
      {data.history_limit && <p>{data.history_limit}</p>}
      <p>과거 롤링 최소 {data.settings.min_rolling_windows}구간.
        {" "}몬테카를로 {data.settings.block_months}개월 블록 · 기간별 {count.format(data.settings.paths)}경로 · 시드 {data.settings.seed}
        {" · "}1·5·10년 최소 이력 {data.settings.min_bootstrap_months.join("·")}개월.</p>
      {(data.price_sources.length > 0 || data.fx_source) && <ul className="list-disc pl-4">
        {data.price_sources.map(source => <SourceNote key={source.symbol} source={source} label="조정종가"/>)}
        {data.fx_source ? <SourceNote source={data.fx_source} label="환율"/> : <li>환율 적용 대상 없음.</li>}
      </ul>}
      {data.assumptions.map(assumption => <p key={assumption}>{assumption}</p>)}
    </div>
  </section>;
}
