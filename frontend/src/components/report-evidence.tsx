import {z} from "zod";

const financialRow = z.object({
  metric:z.string(), start:z.string().nullable().optional(), end:z.string(), basis:z.string(),
  unit:z.string(), scope:z.string(), value:z.union([z.string(),z.number()]), evidence_id:z.string()
});
const calculatedRow = financialRow.omit({metric:true}).extend({
  label:z.string(), inputs:z.array(financialRow).default([]),
});
const companies = z.array(z.object({
  symbol:z.string(), asset_type:z.string(), records:z.array(financialRow).default([]),
  metrics:z.array(calculatedRow).optional().catch(undefined)
}));
const metricLabels:Record<string,string> = {
  revenue:"매출액",operating_income:"영업이익",gross_profit:"매출총이익", net_income:"당기순이익",
  cash:"현금및현금성자산",assets:"자산",liabilities:"부채",equity:"자본",inventory:"재고자산",
  operating_cashflow:"영업현금흐름",ppe_purchases:"유형자산 취득 현금유출",
  current_assets:"유동자산",current_liabilities:"유동부채"
};
const basisLabels:Record<string,string> = {quarter:"단일분기",ytd:"누적",annual:"연간",instant:"기말 시점"};

function basisLabel(row: Pick<z.infer<typeof financialRow>,"basis"|"start"|"end">) {
  if (row.basis==="ytd" && row.start) {
    const days=(Date.parse(row.end)-Date.parse(row.start))/86400000+1;
    if (days>=150 && days<=205) return "반기 누적";
    if (days>=240 && days<=300) return "9개월 누적";
  }
  return basisLabels[row.basis]??row.basis;
}

export function FinancialEvidence({raw,onSource}:{raw:unknown;onSource:(id:string)=>void}) {
  const parsed=companies.safeParse(raw);
  if (!parsed.success) return null;
  return <>{parsed.data.filter(c=>c.asset_type!=="fund"&&c.records.length>0).map(c=>{
    const latest=new Map<string,z.infer<typeof financialRow>>();
    for(const row of c.records){
      const key=[row.metric,basisLabel(row),row.unit,row.scope].join("|");
      if(!latest.has(key)||latest.get(key)!.end<row.end) latest.set(key,row);
    }
    return <details key={c.symbol} className="financial-evidence">
      <summary>{c.symbol} 공식 재무수치</summary><div className="overflow-x-auto"><table>
      <thead><tr>{["계정","기간","기간 유형","범위","값","단위","근거"].map(label=><th key={label}>{label}</th>)}</tr></thead>
      <tbody>{[...latest.values()].map(row=><tr key={row.metric+basisLabel(row)+row.unit+row.scope}>
        <td>{metricLabels[row.metric]??row.metric}</td><td>{row.start?row.start+" ~ ":""}{row.end}</td>
        <td>{basisLabel(row)}</td><td>{row.scope}</td>
        <td>{String(row.value).replace(/^(-?\d+)(?=\.|$)/,s=>s.replace(/\B(?=(\d{3})+(?!\d))/g,","))}</td>
        <td>{row.unit}</td><td><button type="button" className="source-button" onClick={()=>onSource(row.evidence_id)}>원문</button></td>
      </tr>)}</tbody></table></div>
      {!!c.metrics?.length && <>
        <h4>계산 지표와 입력 근거</h4>
        <div className="overflow-x-auto"><table>
          <thead><tr>{["지표","기간","기간 유형","범위","값","계산 근거","입력 원문"].map(label=><th key={label}>{label}</th>)}</tr></thead>
          <tbody>{c.metrics.map(row=><tr key={row.evidence_id}>
            <td>{row.label}</td><td>{row.start?row.start+" ~ ":""}{row.end}</td>
            <td>{basisLabel(row)}</td><td>{row.scope}</td><td>{row.value} {row.unit}</td>
            <td><button type="button" className="source-button" onClick={()=>onSource(row.evidence_id)}>계산식</button></td>
            <td>{row.inputs.map((input,i)=><div key={i}>
              <button type="button" className="source-button" onClick={()=>onSource(input.evidence_id)}>
                {input.end} · {metricLabels[input.metric]??input.metric} {input.value} {input.unit}
              </button>
            </div>)}</td>
          </tr>)}</tbody>
        </table></div>
        <p>기간·통화·범위가 맞는 자료만 사용합니다. FCF 참고치는 영업현금흐름에서 유형자산 취득액만 차감합니다.</p>
      </>}
    </details>;
  })}</>;
}

export function FindingText({claim}:{claim:string}){
  const marker=["\n해석: ","\n조건부 해석: ","\n전달 경로: "].find(k=>claim.includes(k));
  if (!marker) return <p className="whitespace-pre-line">{claim}</p>;
  const index=claim.indexOf(marker);
  const observation=claim.slice(0,index);
  const rest=claim.slice(index+marker.length);
  // The conditional-impact section is part of the finding, not a
  // suffix to discard: splitting it off used to truncate the claim
  // exactly where the condition and its effect were stated.
  const impactAt=rest.indexOf("\n조건부 영향: ");
  const narrative=impactAt>=0 ? rest.slice(0,impactAt) : rest;
  const impact=impactAt>=0 ? rest.slice(impactAt+"\n조건부 영향: ".length) : "";
  return <><p className="whitespace-pre-line">{narrative}</p>
    {impact && <p className="whitespace-pre-line"><strong>조건부 영향</strong>{"\n"}{impact}</p>}
    <details className="finding-observation"><summary>근거가 된 관측 보기</summary>
      <p className="whitespace-pre-line">{observation}</p>
    </details></>;
}
