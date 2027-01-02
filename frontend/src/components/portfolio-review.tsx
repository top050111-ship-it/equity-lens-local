import {issuerInputsSchema, portfolioReviewSchema, type PortfolioScenarios, type ResearchCompany} from "@/lib/data";
import "./portfolio-review.css";

const pct = (n: number) => n.toFixed(2) + "%";
const signed = (n: number) => (n > 0 ? "+" : "") + n.toFixed(2);
const fraction = (n: number) => pct(n * 100);
const points = (n: number) => signed(n * 100) + "%p";

export function IssuerInputs({companies, onSource}: {
  companies?: ResearchCompany[]; onSource?: (ids: string[]) => void;
}) {
  const rows = (companies ?? []).flatMap(company => {
    const input = issuerInputsSchema.safeParse(company.issuer_inputs);
    return input.success ? [{symbol: company.symbol, ...input.data}] : [];
  });
  if (!rows.length) return null;
  return <section className="portfolio-check" aria-label="가치평가와 하방 위험 점검">
    <h3>가치평가와 하방 위험 점검</h3>
    <p>공시·시세 자료와 코드 계산입니다. 해석의 검토 여부는 종목별 논점에 표시합니다.</p>
    <div className="review-scroll"><table>
      <thead><tr><th scope="col">종목</th><th scope="col">가격과 가치평가</th><th scope="col">하방 위험 근거</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.symbol}>
        <th scope="row">{row.symbol}</th>
        {["valuation", "risk"].map(key => {
          const item = key === "valuation" ? row.valuation : row.risk;
          return <td key={key}>{item.text}{item.evidence_ids.length > 0 && (
            <small>{onSource
              ? <button type="button" onClick={() => onSource(item.evidence_ids)}>근거 {item.evidence_ids.length}건</button>
              : `근거 ${item.evidence_ids.join(", ")}`}</small>
          )}</td>;
        })}
      </tr>)}</tbody>
    </table></div>
  </section>;
}

export function PortfolioReview({raw, onSource}: {raw:unknown; onSource?:(ids:string[])=>void}) {
  if (raw === undefined) return null;
  const parsed = portfolioReviewSchema.safeParse(raw);
  if (!parsed.success) return <p>저장한 포트폴리오 점검 자료의 형식을 확인할 수 없습니다.</p>;
  const data = parsed.data;
  if (data.status === "unavailable") return <p>포트폴리오 집계 보류 · {data.reason}</p>;
  const top = data.holdings[0];
  const coverage = data.coverage_pct;
  const gap = data.holdings.find(row=>!row.issuer || !row.macro_link);
  const date = new Date(data.as_of).toLocaleDateString("ko-KR", {timeZone:"Asia/Seoul"});
  return <section className="portfolio-check" aria-label="포트폴리오 점검">
    <h3>포트폴리오 점검</h3>
    <p>보유 기준 {date} (KST) · 현금 제외 주식·ETF</p>
    <p><strong>{top.symbol} {pct(top.weight_pct)}</strong> · 이 종목만 10% 하락하고 환율이 같으면
      전체 원화 평가액은 {pct(-top.isolated_loss_pct)} 감소합니다.</p>
    <dl>
      <div><dt>상위 {Math.min(3,data.holdings.length)}종목</dt><dd>{pct(data.top_three_pct)}</dd></div>
      <div><dt>달러 표시 자산</dt><dd>{pct(data.usd_pct)}</dd></div>
      <div><dt>유효 종목 수</dt><dd>{data.effective_holdings.toFixed(2)}개</dd></div>
      <div><dt>종목·거시 모두 통과</dt><dd>{pct(coverage.both)}</dd></div>
    </dl>
    <p>비중 기준 검토 범위 · 논점 1개 이상 통과 종목 {pct(coverage.issuer)} · 거시 연결 {pct(coverage.macro_link)} · 기술 지표 산출 {pct(coverage.technical)}</p>
    <p>표시 비중은 보고서 입력 시세·환율 기준 참고치입니다. 갱신 실패 시 현재 비중이 아닙니다. 논점 1개 이상 통과한 종목 비중은 주제 전체 검토율이 아니며, 기술 지표 산출 비중은 일부 지표만 계산된 종목도 포함하며 수익률 시나리오 커버리지와 별개입니다.</p>
    {gap && <p className="review-note">검토가 덜 된 종목 중 비중이 가장 큰 종목은 {gap.symbol}({pct(gap.weight_pct)})입니다.
      {" "}{[!gap.issuer && "종목 논점", !gap.macro_link && "거시 연결"].filter(Boolean).join("·")} 근거를 확인하세요.</p>}
    <p>유효 종목 수는 집중도(HHI {data.hhi.toFixed(4)}, 비중 제곱 합)의 역수입니다. ETF 내부 중복과 상관관계는 미반영입니다.</p>
    {data.notes.map(note=><p className="review-note" key={note}>{note}</p>)}
    <details open={data.holdings.length<=5}>
      <summary>비중 순 점검 목록 · {data.holdings.length}종목</summary>
      <ul className="holdings-checks">
        {data.holdings.map(({symbol,currency,weight_pct,isolated_loss_pct,issuer,macro_link,technical,monitor})=>{
          const missing=[!issuer && "종목 논점", !macro_link && "거시 연결", !technical && "기술 지표"].filter(Boolean);
          return <li key={symbol}>
            <div><strong>{symbol} · {currency} · {pct(weight_pct)}</strong><span>단독 −10% 영향 {pct(isolated_loss_pct)}</span></div>
            {!!missing.length && <p className="review-note">미확인 · {missing.join(", ")}</p>}
            {monitor && <p>다음 확인 · {monitor.text}{" "}
              {onSource ? <button type="button" className="source-button" onClick={()=>onSource(monitor.evidence_ids)}>근거 보기</button>
                : monitor.evidence_ids.join(", ")}</p>}
          </li>;
        })}
      </ul>
    </details>
    {!!data.usd_shocks.length && <details>
      <summary>달러 가격·환율 민감도</summary>
      <p>원화 표시 자산은 고정합니다. 달러 자산의 원화 수익률은 (1 + 달러 가격 변동률) × (1 + 환율 변동률) − 1입니다. 환헤지와 기업의 영업 노출은 제외했습니다.</p>
      <div className="review-scroll"><table>
        <thead><tr><th>달러 가격</th><th>원/달러 환율</th><th>전체 원화 영향</th></tr></thead>
        <tbody>{data.usd_shocks.map(row=><tr key={[row.price_pct,row.fx_pct].join("/")}>
          <td>{signed(row.price_pct)}%</td><td>{signed(row.fx_pct)}%</td><td>{signed(row.portfolio_pct)}%</td>
        </tr>)}</tbody>
      </table></div>
    </details>}
    {!!data.topic_gaps.length && <details>
      <summary>주제별 분석 공백 · {data.topic_gaps.length}개</summary>
      <p>전체 주식 내 비중입니다. 한 종목이 여러 주제에 포함될 수 있습니다.</p>
      <div className="review-scroll"><table>
        <thead><tr><th>주제</th><th>검토 대상</th><th>통과 논점 없음</th></tr></thead>
        <tbody>{data.topic_gaps.map(row=><tr key={row.label}>
          <th>{row.label}</th><td>{pct(row.eligible_pct)}</td><td>{pct(row.gap_pct)}</td>
        </tr>)}</tbody>
      </table></div>
    </details>}
  </section>;
}

export function HistoricalRisk({rows}: {rows:PortfolioScenarios["historical_risk"]}) {
  if (!rows?.length) return null;
  return <section className="portfolio-check" aria-label="과거 원화 수익과 위험">
    <h3>현재 비중을 과거에 적용한 원화 수익과 위험</h3>
    <p>{rows[0].end} 월말 기준 · 각 구간 시작에 보고서 비중으로 투자해 리밸런싱 없이 보유한 가상 결과입니다.
      실제 계좌 수익률이나 예측이 아닙니다.</p>
    <div className="review-scroll"><table>
      <thead><tr><th>기간</th><th>누적 수익률</th><th>연환산 변동성</th><th>최대 낙폭</th><th>고점 → 저점</th><th>최저 수익 월</th><th>고점 회복</th></tr></thead>
      <tbody>{rows.map(row=><tr key={row.months}>
        <th>{row.months}개월</th><td>{fraction(row.cumulative_return)}</td>
        <td>{row.annualized_volatility === null ? "—" : fraction(row.annualized_volatility)}</td>
        <td>{fraction(row.max_drawdown)}</td><td>{row.peak_month ? row.peak_month+" → "+row.trough_month : "—"}</td>
        <td>{row.worst_month} ({fraction(row.worst_month_return)})</td>
        <td>{row.drawdown ? row.drawdown.recovery_month ?? "종료 월말까지 미회복" : "—"}</td>
      </tr>)}</tbody>
    </table></div>
    <p>월말 조정종가와 환율을 사용해 월중 낙폭은 보이지 않습니다. 12개월 이상 월수익률의 표본 표준편차에 √12를 곱해 연환산했습니다.</p>
    {rows.map(row=><details key={row.months}>
      <summary>{row.months}개월 수익 기여도 · {row.start}~{row.end}</summary>
      <p>현지 가격·배당 {points(row.local_contribution)} · 환율 {points(row.fx_contribution)} · 교차효과 {points(row.interaction_contribution)}</p>
      <div className="review-scroll"><table>
        <thead><tr><th>종목</th><th>시작 비중</th><th>현지 누적</th><th>환율 변동</th><th>원화 누적</th><th>기여도</th></tr></thead>
        <tbody>{[...row.holdings].sort((a,b)=>a.contribution-b.contribution).map(h=><tr key={h.symbol}>
          <th>{h.symbol}</th><td>{fraction(h.weight)}</td><td>{fraction(h.local_return)}</td>
          <td>{h.currency==="USD"?fraction(h.fx_return):"—"}</td><td>{fraction(h.krw_return)}</td><td>{points(h.contribution)}</td>
        </tr>)}</tbody>
      </table></div>
      {row.drawdown && <>
        <h4>{row.peak_month}~{row.trough_month} 최대 낙폭 기여도</h4>
        <p>고점 당시 비중 × 고점~저점 원화 수익률. 양의 기여도는 같은 기간의 손실을 줄인 효과입니다.</p>
        <div className="review-scroll"><table>
          <thead><tr><th>종목</th><th>고점 비중</th><th>고점~저점 원화 수익률</th><th>낙폭 기여도</th></tr></thead>
          <tbody>{[...row.drawdown.holdings].sort((a,b)=>a.contribution-b.contribution).map(h=><tr key={h.symbol}>
            <th>{h.symbol}</th><td>{fraction(h.peak_weight)}</td><td>{fraction(h.krw_return)}</td><td>{points(h.contribution)}</td>
          </tr>)}</tbody>
        </table></div>
      </>}
    </details>)}
  </section>;
}
