import {useEffect, useRef, useState, type FormEvent} from "react";
import {Plus, Trash2} from "lucide-react";
import {AppShell} from "./app-shell";
import {Button} from "./ui/button";
import {Input} from "./ui/input";
import {emptyManualPosition, manualPortfolioDirty,
        type ManualPosition as Position, type ManualSavedPortfolio as Portfolio}
  from "./manual-portfolio-state";

type Row = Position & {id:number};
const markets = ["KOSPI", "KOSDAQ", "NASDAQ", "NYSE", "AMEX"];
const domestic = (market:string) => market === "KOSPI" || market === "KOSDAQ";
const emptyRow = (id:number):Row => ({id,...emptyManualPosition()});

function localDateTime(value:string|null) {
  if (!value) return "";
  const d = new Date(value);
  return new Date(d.getTime() - d.getTimezoneOffset()*60000).toISOString().slice(0,16);
}

export function ManualPortfolio() {
  const [rows, setRows] = useState<Row[]>([]);
  const [saved, setSaved] = useState<Portfolio|null>(null);
  const [fx,setFx] = useState("");
  const [time,setTime] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const nextId = useRef(1);
  const leaving = useRef(false);
  // Ref guard: state alone lets a same-tick double submit through
  // before the re-render disables the fieldset.
  const busyRef = useRef(false);
  const hasUSD = rows.some(row=>!domestic(row.market));
  // Same unsaved-edit pattern as the hosted panel: edits are compared
  // against the loaded portfolio, shown as dirty, and guarded on page
  // leave (the sidebar links are full page loads).
  const dirty = saved !== null && manualPortfolioDirty(
    rows.map(({id:_,...row})=>row), saved, fx, time, localDateTime(saved.quote_at));
  useEffect(()=>{
    if (!dirty) return;
    const warn = (event:BeforeUnloadEvent)=>{ if (!leaving.current) event.preventDefault(); };
    window.addEventListener("beforeunload",warn);
    return ()=>window.removeEventListener("beforeunload",warn);
  },[dirty]);

  useEffect(()=>{
    const controller = new AbortController();
    (async()=>{
      const response = await fetch("/api/portfolio/manual",{signal:controller.signal,cache:"no-store"});
      const data = await response.json();
      if (!response.ok) throw Error(data.error || "포트폴리오를 읽을 수 없습니다.");
      const portfolio:Portfolio = data;
      setSaved(portfolio);
      setRows(portfolio.positions.length ? portfolio.positions.map(p=>({...p,id:nextId.current++})) : [emptyRow(nextId.current++)]);
      setFx(portfolio.usd_krw ?? "");
      setTime(localDateTime(portfolio.quote_at));
    })().catch(e=>{if (!controller.signal.aborted) setError(e.message)});
    return ()=>controller.abort();
  },[]);

  function change(id:number, field:keyof Position, value:string) {
    setRows(all=>all.map(row=>row.id===id ? {...row,[field]:value} : row));
  }

  async function save(e:FormEvent) {
    e.preventDefault();
    if (!saved || busyRef.current) return;
    busyRef.current = true;
    setBusy(true); setError("");
    try {
      const quoteAt = time===localDateTime(saved.quote_at) ? saved.quote_at : time ? new Date(time).toISOString() : null;
      const positions = rows.map(({id:_,...row})=>({...row,symbol:row.symbol.trim().toUpperCase()}));
      if (new Set(positions.map(p=>p.symbol)).size!==positions.length) throw Error("중복 종목은 한 행으로 합쳐 주세요.");
      const response = await fetch("/api/portfolio/manual",{
        method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({positions,revision:saved.revision,usd_krw:hasUSD?fx:null,quote_at:quoteAt})
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || "입력값을 확인하세요.");
      leaving.current = true;
      window.location.assign("/dashboard?source=manual");
    } catch (e) {
      setError(e instanceof Error ? e.message : "저장에 실패했습니다.");
      busyRef.current = false; setBusy(false);
    }
  }

  return <AppShell active="manual" user="내 컴퓨터 · 로컬 전용">
    <header className="page-heading"><div><h1>포트폴리오 직접 입력</h1>
      <p>보유 수량과 공개 시세 조회 실패 시 사용할 현지 통화 참고 가격을 입력하세요. 저장 시 입력값으로 평가액을 계산하고, 분석 시 공개 가격·환율로 다시 계산합니다.</p></div></header>
    {error && <div className="notice error-notice" role="alert">{error}</div>}
    {!saved ? <p role="status">{error ? "새로고침해 다시 불러오세요." : "보유 내역을 불러오는 중…"}</p> :
    <form onSubmit={save} className="manual-form"><fieldset disabled={busy}>
      <section className="panel settings-panel">
        <h2>보유 종목</h2>
        <p role="status">{dirty ? "저장되지 않은 변경이 있습니다. 저장하기 전에 페이지를 떠나면 사라집니다."
          : saved.revision ? "저장된 내역과 같습니다." : "아직 저장 전입니다."}</p>
        {rows.map((row,index)=><fieldset key={row.id} className="holding-row">
          <legend>종목 {index+1}</legend>
          <div className="holding-fields">
            <label>거래소<select value={row.market} onChange={e=>change(row.id,"market",e.target.value)}>{markets.map(m=><option key={m}>{m}</option>)}</select></label>
            <label>종목 코드<Input required maxLength={24} placeholder={domestic(row.market)?"005930":"RKLB"} value={row.symbol} onChange={e=>change(row.id,"symbol",e.target.value.toUpperCase())}/></label>
            <label>종목명 (선택)<Input maxLength={120} value={row.name} onChange={e=>change(row.id,"name",e.target.value)}/></label>
            <label>자산 유형<select value={row.asset_type} onChange={e=>change(row.id,"asset_type",e.target.value)}>
              <option value="auto">설정에 따름</option><option value="company">기업 주식</option><option value="fund">ETF·펀드</option></select></label>
            <label>보유 수량<Input type="number" step="any" min="0.0000000001" required value={row.quantity} onChange={e=>change(row.id,"quantity",e.target.value)}/></label>
            <label>주당 참고가격 ({domestic(row.market)?"KRW":"USD"})<Input type="number" step="any" min="0.0000000001" required value={row.price} onChange={e=>change(row.id,"price",e.target.value)}/></label>
          </div>
          <Button type="button" variant="ghost" aria-label={'종목 '+(index+1)+' 삭제'} disabled={rows.length===1} onClick={()=>setRows(all=>all.filter(r=>r.id!==row.id))}><Trash2 size={15}/>삭제</Button>
        </fieldset>)}
        <Button type="button" variant="outline" disabled={rows.length>=100} onClick={()=>setRows([...rows,emptyRow(nextId.current++)])}><Plus size={15}/>종목 추가</Button>
      </section>
      <section className="panel settings-panel"><h2>평가 기준</h2>
        <div className="holding-fields valuation-fields">
          {hasUSD&&<label>참고 원/달러 환율 (1 USD당 KRW)<Input type="number" step="any" min="0.0000000001" required value={fx} onChange={e=>setFx(e.target.value)}/></label>}
          <label>가격·환율 기준 시각 (선택)<Input type="datetime-local" value={time} onChange={e=>setTime(e.target.value)}/></label>
        </div>
        <p>기준 시각을 비우면 ‘시각 미확인’으로 표시합니다. 분석 시 공개 시세와 환율을 조회하고, 조회에 실패한 항목에는 입력값을 사용합니다.</p>
        <Button type="submit">{busy?"저장 중…":"저장하고 포트폴리오 보기"}</Button>
      </section>
    </fieldset></form>}
  </AppShell>;
}
