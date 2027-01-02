"use client";
import {useCallback,useEffect,useRef,useState} from "react";
import {Activity,AreaChart,BriefcaseBusiness,Globe2,Layers3,ArrowUpRight,Download,Play,RefreshCw,Info,Link2,ShieldCheck,ArrowRight,AlertTriangle,FileText,Clock3,CheckCircle2,MinusCircle} from "lucide-react";
import {PieChart,Pie,Cell,ResponsiveContainer,Tooltip} from "recharts";
import {Button} from "@/components/ui/button";
import {Tabs,TabsList,TabsTrigger,TabsContent} from "@/components/ui/tabs";
import {Table,TableHeader,TableRow,TableHead,TableBody,TableCell} from "@/components/ui/table";
import {Sheet,SheetContent,SheetHeader,SheetTitle,SheetDescription} from "@/components/ui/sheet";
import {Empty,EmptyHeader,EmptyTitle,EmptyDescription} from "@/components/ui/empty";
import {Skeleton} from "@/components/ui/skeleton";
import {Toaster,toast} from "sonner";
import {FinancialEvidence,FindingText} from "./report-evidence";
import {PortfolioReview,HistoricalRisk,IssuerInputs} from "./portfolio-review";
import {PortfolioScenariosSection} from "./portfolio-scenarios";
import {TechnicalAnalysisSection} from "./technical-analysis";
import {AppShell} from "./app-shell";
import {agentRoles,researchRoles,blankWorkspace,formatPriceHistoryDate,formattedAt,labels,won,sectionDiagnostics,sectionStatusLabel,mainReportComplete,reportHeadline,usageLines,researchMissingItems,groupPartialReasons,collectionDiagnosticLines,crossReviewDiagnosticLines,sourceNatureLabel,type Role,type Workspace,type ResearchReport,type SectionDiagnostic,type PriceHistoryStatus,packetSchema} from "@/lib/data";
import {demoSnapshot,demoReport} from "@/lib/demo";

const colors=["#b63445","#243e61","#53799a","#92aebf","#c6d4df","#667085"];
const icons={portfolio:BriefcaseBusiness,macro:Globe2,synthesis:Layers3,technical_analysis:Activity};

/** Section status badge + reason/missing items, shared by the diagnostics panel and agent cards. */
function StatusBadge({status,label}:{status:SectionDiagnostic["status"],label?:string}) {
  const Icon = status==="completed"?CheckCircle2:status==="partial"?MinusCircle:AlertTriangle;
  const cls = status==="completed"?"text-emerald-700 bg-emerald-50 border-emerald-200":status==="partial"?"text-amber-700 bg-amber-50 border-amber-200":"text-red-700 bg-red-50 border-red-200";
  return <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium ${cls}`}><Icon size={13}/>{label ?? sectionStatusLabel(status)}</span>;
}

/** Which sections completed, which are partial/failed and why, and what is missing. */
function SectionDiagnosticsPanel({report}:{report:ResearchReport}) {
  const rows = sectionDiagnostics(report);
  const missing = researchMissingItems(report);
  const checklist = [...new Set((report.checklist_items ?? [])
    .map(item => item.symbol ? `${item.symbol}: ${item.reason}` : item.reason))];
  const collectionLines = collectionDiagnosticLines(report);
  const crossReviewLines = crossReviewDiagnosticLines(report);
  const partialGroups = groupPartialReasons(report.partial_reasons);
  const partialCount = partialGroups.reduce((count, group) => count + group.reasons.length, 0);
  return (
    <section className="rounded-xl border border-slate-200 bg-slate-50 p-4" aria-label="섹션 상태 및 진단">
      <h3 className="text-sm font-semibold text-slate-900">섹션 상태 · 진단</h3>
      <ul className="mt-2 grid gap-2">
        {rows.map((d) => (
          <li key={d.key} className="flex flex-wrap items-start justify-between gap-2 rounded-lg bg-white px-3 py-2 text-sm">
            <span className="font-medium text-slate-800">{d.label}</span>
            <span className="flex flex-col items-end gap-1">
              <StatusBadge status={d.status} />
              {d.reason && <span className="text-xs text-slate-500">{d.reason}</span>}
              {!!d.missing_items.length && (
                <span className="text-xs text-slate-500">부족: {d.missing_items.join(", ")}</span>
              )}
            </span>
          </li>
        ))}
      </ul>
      {!!partialCount && (
        <details className="mt-2 text-xs leading-5 text-amber-800">
          <summary>부분 완료 원인 {partialGroups.length}개 범주 · 세부 진단 {partialCount}건 보기</summary>
          <ul className="mt-1 grid gap-1 pl-3">{partialGroups.map(group =>
            <li key={group.key}><details>
              <summary>{group.label} · {group.reasons.length}건</summary>
              <ul className="list-disc pl-5">{group.reasons.map(reason =>
                <li key={reason}>{reason}</li>)}</ul>
            </details></li>)}</ul>
        </details>
      )}
      {report.preliminary && (
        <p className="mt-2 text-xs leading-5 text-amber-800">중간 저장본입니다. 기술적 분석이 끝나기 전이라 최종본이 아닙니다.</p>
      )}
      {!!missing.length && (
        <details className="mt-2 text-xs leading-5 text-slate-500">
          <summary>필수 자료·분석 누락 ({missing.length}건) 보기</summary>
          <ul className="list-disc pl-5">{missing.map((reason, index) =>
            <li key={index}>{reason}</li>)}</ul>
        </details>
      )}
      {!!checklist.length && (
        <details className="mt-2 text-xs leading-5 text-slate-500">
          <summary>후속 확인 체크리스트 ({checklist.length}건) 보기</summary>
          <ul className="list-disc pl-5">{checklist.map(reason => <li key={reason}>{reason}</li>)}</ul>
        </details>
      )}
      {!!collectionLines.length && (
        <div className="mt-2">
          <p className="text-xs leading-5 text-slate-500">{collectionLines[0]}</p>
          {collectionLines.length > 1 && <details className="text-xs leading-5 text-slate-500">
            <summary>공급처별 수집 진단 보기</summary>
            {collectionLines.slice(1).map((line, index) => <p key={index}>{line}</p>)}
          </details>}
        </div>
      )}
      {!!crossReviewLines.length && (
        <div className="mt-2">
          {crossReviewLines.map(line => (
            <p key={line} className="text-xs leading-5 text-slate-500">{line}</p>
          ))}
        </div>
      )}
      <div className="mt-3 border-t border-slate-200 pt-2">
        <h4 className="text-xs font-semibold text-slate-700">모델 사용량·비용</h4>
        {usageLines(report).map(line => (
          <p key={line} className="mt-1 text-xs leading-5 text-slate-500">{line}</p>
        ))}
      </div>
      {!missing.length && mainReportComplete(report) && (
        <p className="mt-2 text-xs text-slate-500">필수 자료 수집과 분석이 완료되었습니다.</p>
      )}
    </section>
  );
}

function PriceHistoryStatusPanel({report}:{report:ResearchReport}) {
  const items = report.price_history_status ?? [];
  if (!items.length) return null;
  const okCount = items.filter((p) => p.status === "ok").length;
  return (
    <section className="rounded-xl border border-slate-200 bg-slate-50 p-4" aria-label="가격 이력 상태">
      <h3 className="text-sm font-semibold text-slate-900">가격 이력</h3>
      <p className="mt-1 text-xs leading-5 text-slate-500">
        기술적 분석의 입력이 되는 일별 종가 수집 상태입니다. {okCount}/{items.length}개 종목 확보.
      </p>
      <ul className="mt-2 grid gap-2">
        {items.map((p: PriceHistoryStatus) => (
          <li key={p.symbol} className="flex flex-wrap items-start justify-between gap-2 rounded-lg bg-white px-3 py-2 text-sm">
            <span className="font-medium text-slate-800">{p.symbol}{p.yahoo_symbol && p.yahoo_symbol !== p.symbol ? ` · ${p.yahoo_symbol}` : ""}</span>
            <span className="flex flex-col items-end gap-1">
              <StatusBadge status={p.status === "ok" ? "completed" : "failed"} label={p.status === "missing" ? "가격 이력 부족" : undefined} />
              {p.status === "ok" && (
                <span className="text-xs text-slate-500">
                  {p.source ? p.source + " · " : ""}데이터 {p.data_points}개{p.as_of ? ` · 기준 ${formatPriceHistoryDate(p.as_of)}` : ""}{p.cached ? " · 캐시" : ""}{p.cache_age_seconds !== undefined ? ` · 캐시 경과 ${Math.round(p.cache_age_seconds / 60)}분` : ""}
                </span>
              )}
              {p.cache_fetched_at && <span className="text-xs text-slate-500">캐시 수집 {formattedAt(p.cache_fetched_at)}</span>}
              {p.reason && <span className="text-xs text-slate-500">{p.reason}</span>}
              {p.warnings?.map((warning,index)=><span key={index} className="text-xs text-slate-500">{warning}</span>)}
            </span>
          </li>
        ))}
      </ul>
      <p className="mt-2 text-xs leading-5 text-slate-500">
        지표는 종목별로 한 출처의 일별 종가에서 계산합니다. 가격 조정 기준은 출처마다 다를 수 있습니다.
      </p>
    </section>
  );
}

async function saveText(r:ResearchReport,demo:boolean,query:string){
 if(!demo){
  try {
   const res=await fetch("/api/report/markdown"+query,{cache:"no-store"});
   if(!res.ok){const detail=await res.json().catch(()=>({}));throw Error(detail.error||"Markdown 보고서를 불러올 수 없습니다.");}
   const url=URL.createObjectURL(await res.blob());const a=document.createElement("a");a.href=url;a.download="equity-lens-report.md";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  } catch(e) {toast.error(e instanceof Error?e.message:"저장 실패");}
  return;
 }
 const lines=["# Equity Lens · "+(demo?"가상 시연 보고서":"리서치 보고서"),"",`기준: ${r.created_at}`,"",...r.warnings];
 for(const role of researchRoles){const stage=r[role];lines.push("",`## ${labels[role].name} · ${stage.status}`,"",stage.report.summary);for(const f of stage.report.findings)lines.push("",`### ${f.subject}`,f.claim,`분류: ${f.kind} / 근거: ${f.evidence_ids.join(", ")}`,`반대 근거: ${f.counterpoint}`,`재검토 조건: ${f.revisit_when}`);for(const c of stage.report.conflicts)lines.push("",`### ${c.issue}`,`기업: ${c.portfolio_view}`,`거시: ${c.macro_view}`,`평가: ${c.assessment}`);lines.push("","확인 사항",...stage.report.watchlist.map(x=>"- "+x),"","한계",...stage.report.limitations.map(x=>"- "+x));}
 // Technical analysis (demo only; the live path downloads the server markdown).
 if(r.technical_analysis?.length){
  lines.push("","## 04 기술적 분석 에이전트");
  for(const ta of r.technical_analysis){
   lines.push("",`### ${ta.symbol} · ${ta.status ?? "관측 신호"}`);
   if(ta.indicators?.rsi_14 != null) lines.push(`RSI(14일): ${ta.indicators.rsi_14}`);
   for(const s of ta.signals) lines.push(`- ${s.indicator}: ${s.observation} (조건: ${s.condition}, 신뢰도: ${s.confidence}, 기간: ${s.timeframe})`);
   if(ta.reason) lines.push(`사유: ${ta.reason}`);
   lines.push("기술적 지표는 과거 가격·거래량에서 관측된 신호일 뿐이며, 매수·매도 추천이 아닙니다.");
  }
 }
 // Price history status (demo only; the live path downloads the server markdown).
 if(r.price_history_status?.length){
  lines.push("","## 가격 이력");
  for(const p of r.price_history_status){
   lines.push("",`### ${p.symbol} · ${p.status==="ok"?"확보":"없음"}`);
   if(p.status==="ok") lines.push(`${p.source ? p.source + " · " : ""}데이터 ${p.data_points}개${p.as_of?` · 기준 ${p.as_of}`:""}${p.cached?" · 캐시":""}`);
   if(p.reason) lines.push(`사유: ${p.reason}`);
  }
 }
 lines.push("","## 출처",...r.sources.map(s=>`- [${s.id}] ${s.title} · ${s.provider}\n  ${s.url}`));
 const url=URL.createObjectURL(new Blob([lines.join("\n")],{type:"text/markdown;charset=utf-8"}));const a=document.createElement("a");a.href=url;a.download=demo?"equity-lens-demo.md":"equity-lens-report.md";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
export function ResearchConsole({demo=false,user}:{demo?:boolean,user?:string}){
 const manual=!demo && new URLSearchParams(location.search).get("source")==="manual";
 const query=manual?"?source=manual":"";
 const [data,setData]=useState<Workspace>(demo?{...blankWorkspace,snapshot:demoSnapshot,report:demoReport}:blankWorkspace);
 const [loading,setLoading]=useState(!demo),[error,setError]=useState("");
 const [role,setRole]=useState<Role>("synthesis"),[sourceIds,setSourceIds]=useState<string[]|null>(null),[busy,setBusy]=useState(false);
 // Ref guards: state alone lets a same-tick double click through
 // before the re-render disables the button (duplicate job POSTs).
 const busyRef=useRef(false),savingRef=useRef(false);
 const refresh=useCallback(async(quiet=false)=>{if(demo)return;try{const res=await fetch("/api/workspace"+query,{cache:"no-store"});const d=await res.json() as Workspace & {error?:string;token?:string};if(!res.ok)throw new Error(d.error);setData({...d,...(d.snapshot||d.report?packetSchema.parse({...(d.snapshot?{snapshot:d.snapshot}:{}),...(d.report?{report:d.report}:{})}):{})});setError("");if(!quiet)toast.success("저장된 최신 자료를 불러왔습니다.");}catch(e){setError(e instanceof Error?e.message:"불러오기에 실패했습니다.");}finally{setLoading(false);}},[demo,query]);
 useEffect(()=>{if(demo)return;void refresh(true);const id=setInterval(()=>{if(!document.hidden)void refresh(true)},10000);return()=>clearInterval(id)},[refresh,demo]);
 useEffect(()=>{
  type MC={registerTool:(tool:unknown,options:{signal:AbortSignal})=>void|Promise<void>};
  const ctx=(document as Document&{modelContext?:MC}).modelContext;if(!ctx)return;const lifecycle=new AbortController();
  Promise.resolve(ctx.registerTool({name:"select_research_agent",title:"에이전트 보고서 선택",description:"표시할 에이전트 보고서를 선택합니다. 새 AI 분석을 요청하지 않습니다.",inputSchema:{type:"object",properties:{role:{type:"string",enum:agentRoles}},required:["role"],additionalProperties:false},annotations:{readOnlyHint:false,untrustedContentHint:true},execute:(input:unknown)=>{const v=input as {role?:Role};if(!v||!agentRoles.includes(v.role as Role))throw new Error("유효한 에이전트를 선택해야 합니다.");setRole(v.role!);document.getElementById("report-panel")?.scrollIntoView({behavior:"smooth"});return {selected:v.role,data_mode:demo?"synthetic_demo":"private_workspace"};}},{signal:lifecycle.signal})).catch(()=>{});return()=>lifecycle.abort();
 },[demo]);
 async function analyze(){if(demo){setRole("synthesis");document.getElementById("report-panel")?.scrollIntoView({behavior:"smooth"});toast.info("미리 작성한 시연 결과입니다. 실제 AI를 호출하지 않습니다.");return;}
  if(busyRef.current)return;busyRef.current=true;
  setBusy(true);try{const res=await fetch("/api/jobs"+query+(manual&&data.revision?"&revision="+encodeURIComponent(data.revision):""),{method:"POST"});const d=await res.json() as Workspace & {error?:string;token?:string};if(!res.ok)throw new Error(d.error);toast.success("분석을 요청했습니다. 수집기가 순서대로 실행합니다.");await refresh(true);}catch(e){toast.error(e instanceof Error?e.message:"분석 요청에 실패했습니다.");}finally{busyRef.current=false;setBusy(false);}
 }
 const s=data.snapshot,r=data.report;
 async function saveReport(){if(!r||savingRef.current)return;savingRef.current=true;try{await saveText(r,demo,query);}finally{savingRef.current=false;}}
 const online=!!data.heartbeat&&Date.now()-Date.parse(data.heartbeat)<90000;
 const pending=!!data.job&&["queued","running"].includes(data.job.status);
 const topWeight=s?Math.max(0,...s.positions.map(p=>p.weight_pct)):0;
 const sources=r?.sources.filter(s=>!sourceIds||sourceIds.includes(s.id))||[];
 // Per-section diagnostics (completed / partial / failed + reason + missing items).
 const diagnostics=r?sectionDiagnostics(r):[];
 const diagByKey=new Map(diagnostics.map(d=>[d.key,d]));
 const technicalStatus = diagByKey.get("technical_analysis")?.status;
 const technicalLabel = technicalStatus === "failed" && diagByKey.get("price_history")?.status === "failed"
   ? "가격 이력 부족" : undefined;
 const currentJobReport = !!r?.run_id && r.run_id === data.job?.id;
 const technicalPending = !!r?.preliminary || (currentJobReport && pending && !technicalStatus);
 const technicalError = currentJobReport ? data.job?.technical_error : undefined;
 const baseComplete = !!r && mainReportComplete(r);
 const agentStatus = r ? reportHeadline(r) : online ? "연결됨" : "연결 대기";
 return <AppShell active={demo?"demo":"dashboard"} user={user}><Toaster richColors position="bottom-right"/>
  <header className="page-heading"><div><div className="eyebrow">INVESTMENT RESEARCH CONSOLE</div><h1>{demo?"리서치 콘솔":"내 포트폴리오"}</h1><p>기업과 시장을 따로 읽고, 근거를 함께 검토합니다.</p></div><div className="flex gap-2 flex-wrap">{!demo&&<Button variant="outline" onClick={()=>refresh()} aria-label="최신 자료 불러오기"><RefreshCw size={16}/>새로고침</Button>}<Button onClick={analyze} disabled={busy||pending||(manual&&!data.snapshot)} className="h-11 px-5"><Play size={15}/>{pending?"분석 진행 중":demo?"시연 보고서 열기":"ANALYZE · 분석 요청"}</Button></div></header>
  {!demo&&<nav aria-label="포트폴리오 선택" className="mb-4 flex flex-wrap gap-2">
    <Button asChild variant={manual?"outline":"default"}><a href="/dashboard" aria-current={!manual?"page":undefined}>계좌·저장 자료</a></Button>
    <Button asChild variant={manual?"default":"outline"}><a href="/dashboard?source=manual" aria-current={manual?"page":undefined}>수기 포트폴리오</a></Button>
    <Button asChild variant="ghost"><a href="/portfolio/manual">보유 종목 입력·수정<ArrowRight size={15}/></a></Button>
  </nav>}
  <div className={demo?"notice demo-notice":"notice private-notice"}>{demo?<FlaskIcon/>:<ShieldCheck size={17}/>}<span>{demo?<><strong>가상 데이터 시연</strong><span className="notice-divider">|</span>가격·뉴스·보고서는 예시입니다. 실제 계좌나 AI에 연결되어 있지 않습니다.</>:<><strong>나만의 리서치 공간</strong><span className="notice-divider">|</span>마지막 수신 {formattedAt(data.updated_at)} · 화면은 10초마다 확인합니다.</>}</span>{demo&&<a href={import.meta.env.VITE_PUBLIC_DEMO_ONLY==="true"?"/project":"/dashboard"}>{import.meta.env.VITE_PUBLIC_DEMO_ONLY==="true"?"프로젝트 소개":"내 데이터 연결"}<ArrowRight size={15}/></a>}</div>
  {error&&<div role="alert" className="notice error-notice"><AlertTriangle size={18}/>{error}<Button size="sm" variant="outline" onClick={()=>refresh()}>다시 시도</Button></div>}
  {loading?<div className="grid gap-4 md:grid-cols-3 py-6">{[1,2,3].map(n=><Skeleton className="h-32 rounded-xl" key={n}/>)}</div>:<>
  <div className="metrics-grid"><Metric label={s?.valuation_status==="recent_market_quotes"?"주식 평가액 · 현금 제외":"주식 평가액(참고) · 현금 제외"} value={s?won(s.calculated_equity_value_krw):"—"} foot={demo?"가상 환율 1 USD = 1,400 KRW":s?.valuation_at?"계산 "+formattedAt(s.valuation_at)+" · 시세/환율 기준 확인":"계산 시각 미확인 · 원화 환산 참고치"}/><Metric label="보유 종목" value={s?`${s.positions.length}`:"—"} foot="국내 · 미국 주식과 ETF" suffix="종목"/><Metric label="최대 종목 비중" value={s?topWeight.toFixed(1)+"%":"—"} foot={s?.positions.find(p=>p.weight_pct===topWeight)?.name||"자료 연결 대기"}/><Metric label="에이전트 상태" value={demo?"DEMO":pending&&!currentJobReport?"분석 중":agentStatus} foot={demo?"4개의 역할 · 시연 결과":r?"저장된 보고서 상태 · 연결 상태와 별개":online?"연결됨 · 첫 보고서 대기":"결과 파일을 가져오거나 수집기를 실행하세요"} compact/></div>
  <div className="overview-grid">
   <section className="panel portfolio-panel"><div className="panel-heading"><div><h2>포트폴리오 구성</h2><p>선택한 포트폴리오 평가액 기준 비중 · 아래 분석 결과의 입력 시점과 다를 수 있음</p></div><span className="quiet-badge">{demo?"SAMPLE":s?"MY PORTFOLIO":"NO DATA"}</span></div>
    {s&&!demo&&<div className="mb-2 text-xs leading-5 text-slate-500">
      {s.valuation_status==="recent_market_quotes"?"최근 공개 시세·종가 반영(실시간 보장 아님)":"저장·수기 가격 또는 확인되지 않은 입력값 기준 참고치"}
      {s.fx&&<> · 적용 USD/KRW {s.fx.midRate.toLocaleString("ko-KR",{maximumFractionDigits:4})} · {s.fx.source} · {formattedAt(s.fx.validFrom)}{s.fx_refresh_status==="failed"?" (갱신 실패·참고 환율)":s.fx_refresh_status==="quote"?" (공개 관측)":s.fx_refresh_status==="completed_close"?" (완료 기준환율)":" (갱신 여부 미확인)"}</>}
    </div>}
    {s&&s.positions.length>0?<><div className="allocation-area"><div className="donut-wrap"><ResponsiveContainer width="100%" height={206}><PieChart><Pie data={s.positions} dataKey="weight_pct" nameKey="name" innerRadius={69} outerRadius={92} paddingAngle={2} stroke="none">{s.positions.map((p,i)=><Cell key={p.symbol} fill={colors[i%colors.length]}/>)}</Pie><Tooltip formatter={value=>Number(value).toFixed(1)+"%"}/></PieChart></ResponsiveContainer><div className="donut-center"><strong>{s.positions.length}</strong><span>HOLDINGS</span></div></div><div className="allocation-legend">{s.positions.slice(0,6).map((p,i)=><div key={p.symbol}><span className="color-key" style={{background:colors[i%colors.length]}}/><span>{p.name}</span><strong>{p.weight_pct.toFixed(1)}<small>%</small></strong></div>)}{s.positions.length>6&&<span className="meta">외 {s.positions.length-6}개 종목은 아래 표에서 확인</span>}</div></div>
    <Table><TableHeader><TableRow><TableHead>종목</TableHead><TableHead className="text-right">가격</TableHead><TableHead className="text-right">수량</TableHead><TableHead className="text-right">비중</TableHead><TableHead className="text-right">시세 기준</TableHead></TableRow></TableHeader><TableBody>{s.positions.map((p,i)=><TableRow key={p.symbol}><TableCell><div className="ticker-cell"><span className="ticker-mark" style={{color:colors[i%colors.length],background:colors[i%colors.length]+"12"}}>{p.symbol.slice(0,2)}</span><div><strong>{p.name}</strong><small>{p.symbol} · {p.market}</small></div></div></TableCell><TableCell className="text-right tabular-nums whitespace-nowrap">{p.currency==="USD"?"$":"₩"}{p.price.toLocaleString("ko-KR",{maximumFractionDigits:2})}</TableCell><TableCell className="text-right tabular-nums">{p.quantity.toLocaleString("ko-KR",{maximumFractionDigits:5})}</TableCell><TableCell className="text-right tabular-nums font-semibold">{p.weight_pct.toFixed(1)}%</TableCell><TableCell className="text-right"><span className="meta whitespace-nowrap">{demo?"가상 가격":formattedAt(p.price_at)}</span>{!demo&&<span className="block text-xs text-slate-500">{p.price_source} · {p.price_quality}{p.price_refresh_status==="failed"?" · 갱신 실패":p.price_refresh_status==="completed_close"?" · 완료 거래일 종가":""}</span>}</TableCell></TableRow>)}</TableBody></Table></>:<Empty className="min-h-80"><EmptyHeader><BriefcaseBusiness className="mx-auto text-slate-400" size={32}/><EmptyTitle>{s?"보유 주식이 없습니다":"포트폴리오를 연결해 주세요"}</EmptyTitle><EmptyDescription>{manual?"보유 종목을 직접 입력하면 종목별 평가액과 비중을 확인할 수 있습니다.":"계좌 자료를 연결하거나 수기 포트폴리오에 보유 종목을 직접 입력하세요."}</EmptyDescription></EmptyHeader><Button asChild variant="outline"><a href={manual?"/portfolio/manual":"/connect"}>{manual?"종목 직접 입력":"데이터 연결"}<ArrowRight size={15}/></a></Button></Empty>}
    <div className="panel-foot"><Clock3 size={14}/>보유 수량 기준 {formattedAt(s?.as_of)}{demo&&" · 시연 시점"}{!demo&&" · 갱신 실패 시 저장 가격·환율 참고"}</div>
   </section>
   <section className="agents-panel">
    <div className="flex justify-between items-center"><span className="micro-label">AGENT CONSOLE</span><span className="agent-count">{agentRoles.length} AGENTS</span></div>
    <h2>네 가지 분석 역할</h2>
    <p className="agents-intro">기업과 거시 분석을 종합하고, 일별 시세에서 기술적 지표를 계산합니다.</p>
    <div className="agent-stack">{agentRoles.map(key=>{
      const Icon=icons[key], diag=diagByKey.get(key);
      return <button key={key} className={"agent-card "+(role===key?"selected":"")} aria-pressed={role===key}
        onClick={()=>{setRole(key);document.getElementById("report-panel")?.scrollIntoView({behavior:"smooth"})}}>
        <span className="agent-icon"><Icon size={20}/></span>
        <span className="flex-1"><span className="agent-title"><small>{labels[key].number}</small>{labels[key].name}</span><span className="agent-sub">{labels[key].sub}</span></span>
        <span className="agent-state">{demo ? "시연" : key === "technical_analysis" && technicalPending ? "조회 중"
          : key === "technical_analysis" && technicalLabel ? technicalLabel
          : diag ? sectionStatusLabel(diag.status) : r ? "기록 없음" : "대기"}</span>
      </button>;
    })}</div>
    <div className="agent-method"><ShieldCheck size={16}/><span>거시 에이전트는 보유 종목을 입력받지 않습니다.</span></div>
    {!demo&&data.job&&<div className="job-status" role="status">최근 요청: {
      data.job.status === "queued" ? "수집기 대기"
        : data.job.status === "running" ? currentJobReport ? `${agentStatus} · 기술적 분석 진행 중` : "수집·분석 진행 중"
        : data.job.status === "complete" || (data.job.status === "partial" && currentJobReport && baseComplete) ? "완료"
        : data.job.status === "partial" ? "부분 완료" : "실패"
    }{data.job.error&&<p>{data.job.error}</p>}</div>}
   </section>
  </div>
  <div className="research-grid"><section className="panel report-panel" id="report-panel"><div className="panel-heading"><div><h2>리서치 보고서</h2><p>{r?formattedAt(r.created_at):"첫 번째 분석을 기다리고 있습니다"}</p></div><Button variant="outline" size="sm" disabled={!r} onClick={saveReport}><Download size={15}/>저장</Button></div>
   {r&&<p className="px-4 pt-3 text-xs leading-5 text-slate-500">이 보고서는 정보 제공과 개인 리서치 기록을 위한 것이며, 투자 자문이나 특정 종목의 매수·매도 추천이 아닙니다.</p>}
   {r&&<div className="px-4 pt-4"><SectionDiagnosticsPanel report={r}/></div>}
   <Tabs value={role} onValueChange={v=>setRole(v as Role)}><TabsList variant="line" className="report-tabs">{agentRoles.map(key=><TabsTrigger key={key} value={key}>{labels[key].number} {labels[key].tab}</TabsTrigger>)}</TabsList>{researchRoles.map(key=><TabsContent key={key} value={key} className="report-content">{r?<><div className="summary-box"><span className="micro-label">{r[key].status==="failed"?"ANALYSIS UNAVAILABLE":"RESEARCH BRIEF"}{demo&&" · DEMO"}</span><p className="whitespace-pre-line">{r[key].report.summary}</p></div>
    {key==="portfolio"&&<PortfolioReview raw={r.research_v2?.portfolio_review} onSource={setSourceIds}/>}
    {key==="portfolio"&&<IssuerInputs companies={r.research_v2?.companies} onSource={setSourceIds}/>}
    {key==="synthesis"&&r.portfolio_scenarios&&<>
      {!!r.research_v2?.link_repair&&<p>과거 경로와 시나리오는 복구 전 보고서 비중 기준입니다.</p>}
      <HistoricalRisk rows={r.portfolio_scenarios.historical_risk}/>
      <PortfolioScenariosSection data={r.portfolio_scenarios}/>
    </>}
    {key==="portfolio"&&<FinancialEvidence raw={r.research_v2?.companies} onSource={id=>setSourceIds([id])}/>}
    {r[key].report.findings.map((f,i)=><article className="finding" key={i}><div className="finding-title"><h3>{f.subject}</h3><span className="quiet-badge">{({fact:"사실",inference:"해석",scenario:"조건부 시나리오"})[f.kind]}</span></div><FindingText claim={f.claim}/><div className="counterpoint"><span>반대 설명</span><p>{f.counterpoint}</p><span>재검토 조건</span><p>{f.revisit_when}</p></div><div className="finding-bottom"><button onClick={()=>setSourceIds(f.evidence_ids)} className="source-button"><Link2 size={14}/>근거 {f.evidence_ids.length}개 보기<ArrowUpRight size={13}/></button><span className="meta">근거 기반 신뢰도 {({low:"낮음",medium:"보통",high:"높음"})[f.confidence]}{f.confidence_reason?` · ${f.confidence_reason}`:""}</span></div></article>)}
    {!!r[key].report.conflicts.length&&<div className="conflicts"><h3><Layers3 size={16}/>두 분석의 충돌 지점</h3>{r[key].report.conflicts.map((c,i)=><div key={i}><h4>{c.issue}</h4><div className="conflict-views"><p><span>기업 관점</span>{c.portfolio_view}</p><p><span>거시 관점</span>{c.macro_view}</p></div><p className="conflict-assessment">{c.assessment}</p></div>)}</div>}
    {!!r[key].report.watchlist.length&&<div className="next-check"><h3>다음 확인 사항</h3>{r[key].report.watchlist.map((x,i)=><div key={i}><span>{String(i+1).padStart(2,"0")}</span>{x}</div>)}</div>}
    <details className="limitations"><summary>분석 한계 및 수집 경고 ({r[key].report.limitations.length+r.warnings.length+(s?.warnings.length||0)+researchMissingItems(r).length})</summary><ul>{[...r[key].report.limitations,...r.warnings,...(s?.warnings||[]),...researchMissingItems(r).map(m=>`부족 항목: ${m}`)].map((x,i)=><li key={i}>{x}</li>)}</ul></details>
   </>:<Empty className="min-h-80"><EmptyHeader><FileText className="mx-auto text-slate-400" size={32}/><EmptyTitle>아직 분석 보고서가 없습니다</EmptyTitle><EmptyDescription>{manual?"위의 분석 요청을 누르면 저장한 보유 종목으로 보고서를 작성합니다.":"결과 JSON을 가져오거나 연결된 수집기에 분석을 요청하세요."}</EmptyDescription></EmptyHeader><Button asChild variant="outline"><a href="/connect">연결 방법 확인</a></Button></Empty>}</TabsContent>)}
    <TabsContent value="technical_analysis" className="report-content">
      {r ? <>
        <div className="summary-box">
          <span className="micro-label">{labels.technical_analysis.name}{demo&&" · 시연"}</span>
          <p>일별 종가와 거래량으로 이동평균, RSI, MACD 등 종목별 지표를 계산합니다.</p>
          {technicalStatus&&<StatusBadge status={technicalStatus} label={technicalLabel}/>}
        </div>
        {technicalError&&<p className="mt-4 text-sm text-slate-600">{technicalError}</p>}
        <div className="mt-4"><PriceHistoryStatusPanel report={r}/></div>
        {r.technical_analysis.length ? r.technical_analysis.map(ta=><TechnicalAnalysisSection key={ta.symbol} data={ta}/>)
          : <p className="mt-4 text-sm text-slate-600">{technicalPending ? "가격 이력을 조회하고 있습니다." : diagByKey.get("technical_analysis")?.reason ?? "저장된 기술적 분석 결과가 없습니다."}</p>}
      </> : <Empty className="min-h-80"><EmptyHeader><EmptyTitle>기술적 분석 결과 대기</EmptyTitle><EmptyDescription>분석을 요청하면 종목별 가격 이력과 지표가 표시됩니다.</EmptyDescription></EmptyHeader></Empty>}
    </TabsContent>
   </Tabs>
  </section><aside className="evidence-aside"><div className="panel"><div className="panel-heading"><div><h2>뉴스와 근거</h2><p>{demo?"가상 시나리오 2개":`수집 자료 ${r?.sources.length||0}개`}</p></div><BookIcon/></div>{r?.sources.length?<div className="source-feed">{r.sources.slice(0,7).map((s,i)=><button onClick={()=>setSourceIds([s.id])} key={s.id}><span className="meta">{String(i+1).padStart(2,"0")} / {s.provider}</span><strong>{s.title}</strong><span className="source-feed-bottom">{demo?"시연 가정":sourceNatureLabel(s)}<ArrowUpRight size={15}/></span></button>)}<Button variant="ghost" className="w-full" onClick={()=>setSourceIds(r.sources.map(s=>s.id))}>근거 전체 보기<ArrowRight size={15}/></Button></div>:<p className="p-6 text-slate-500 text-sm leading-6">수집된 뉴스·시세·경제지표의 출처가 여기에 표시됩니다.</p>}</div><div className="reading-note"><Info size={18}/><div><h3>판단보다 먼저, 근거 확인</h3><p>각 주장의 출처와 반대 근거를 함께 읽어 주세요. 뉴스 요약과 모델의 해석은 구분해서 표시합니다.</p></div></div></aside></div>
  </>}
  <footer className="page-footer"><span>Equity Lens · Investment Research</span><span>{demo ? "시세 발생 시각과 화면 수신 시각은 다를 수 있습니다" : null}</span></footer>
  <Sheet open={sourceIds!==null} onOpenChange={open=>!open&&setSourceIds(null)}><SheetContent className="overflow-y-auto sm:max-w-xl w-full"><SheetHeader><SheetTitle>분석에 사용한 근거</SheetTitle><SheetDescription>{demo?"가상의 조건을 설명하는 시연 자료입니다. 링크는 기관의 참고 페이지입니다.":"원문·발표 시각과 해석이 일치하는지 확인해 주세요."}</SheetDescription></SheetHeader><div className="px-6 pb-8">{sources.map(s=><article className="source-detail" key={s.id}><span className="meta">{s.provider} · {s.id}</span><h3>{s.title}</h3><p>{s.content}</p><small>{typeof s.observed_at==="string"?formattedAt(s.observed_at):"관측 시각 미확인"}</small><a href={s.url} target="_blank" rel="noreferrer noopener">{demo?"기관 참고 페이지":"출처 열기"}<ArrowUpRight size={16}/></a></article>)}</div></SheetContent></Sheet>
 </AppShell>;
}
function Metric({label,value,foot,suffix,compact}:{label:string,value:string,foot:string,suffix?:string,compact?:boolean}){return <div className="metric"><span>{label}</span><div className={compact?"metric-value compact":"metric-value"}>{value}{suffix&&value!=="—"&&<small>{suffix}</small>}</div><p>{foot}</p></div>}
function FlaskIcon(){return <AreaChart size={18}/>}
function BookIcon(){return <FileText size={18} className="text-slate-400"/>}
