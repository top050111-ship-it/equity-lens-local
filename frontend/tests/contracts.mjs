import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import {fileURLToPath,pathToFileURL} from 'node:url';
import ts from 'typescript';

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const temp=path.join(root,'src/lib',`data.contracts.${process.pid}.mjs`);
try {
 const source=fs.readFileSync(path.join(root,'src/lib/data.ts'),'utf8');
 fs.writeFileSync(temp,ts.transpileModule(source,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ESNext}}).outputText);
 const {portfolioReviewSchema,agentRoles,reportSchema,snapshotSchema,mainReportComplete,reportHeadline,usageLines,sectionDiagnostics}=await import(pathToFileURL(temp));
 const at='2026-11-16T00:00:00Z';
 const sourceRow={id:'Efixture',provider:'fixture',title:'fixture',content:'fixture only',url:'https://example.com',kind:'financial',period_end:'2026-09-30',primary:true};
 const stage={status:'failed',report:{summary:'fixture',findings:[],conflicts:[],watchlist:[],limitations:[]}};
 const report={created_at:at,complete:false,portfolio:stage,macro:stage,synthesis:stage,sources:[sourceRow],
               research_v2:{companies:[],quality:{companies:0}},warnings:[]};
 const parsed=reportSchema.parse(report);
 assert.deepEqual(parsed.research_v2,report.research_v2);
 assert.equal(parsed.sources[0].period_end,sourceRow.period_end);
 const large=structuredClone(report);
 while(large.sources.length<1000)large.sources.push({...sourceRow,id:'Efixture'+large.sources.length});
 assert.equal(reportSchema.parse(large).sources.length,1000);
 const emptyComplete=structuredClone(report);emptyComplete.complete=true;
 for(const key of ['portfolio','macro','synthesis'])emptyComplete[key].status='ok';
 assert.throws(()=>reportSchema.parse(emptyComplete));
 assert.throws(()=>snapshotSchema.parse({as_of:at,calculated_equity_value_krw:'NaN',positions:[]}));
 const technical = reportSchema.parse({
   ...report,
   warnings: Array.from({length: 310}, (_, index) => `경고 ${index}`),
   technical_analysis: {
     RKLB: {status:"insufficient_data",reason:"관측 부족",data_points:12},
     VOO: {status:"ok",data_points:220,as_of:"2026-11-16",price_basis:"원시 종가(배당·분할 미조정)",currency:"USD",
           indicators:{rsi_14:52,support_resistance:{support:90,resistance:110,window_sessions:60,basis:"종가 극값"}}},
   },
   price_history_status: {VOO:{status:"ok",symbol:"VOO",currency:"USD",price_basis:"원시 종가(배당·분할 미조정)"}},
   diagnostics: {missing_items:[{section:"technical_analysis",symbol:"RKLB",reason:"관측 부족"}]},
 });
 assert.deepEqual(technical.technical_analysis.map(row=>[row.symbol,row.status]),[
   ["RKLB","failed"],["VOO","completed"],
 ]);
 assert.deepEqual(technical.diagnostics.missing_items, ["RKLB: 관측 부족"]);
 assert.equal(technical.warnings.length, 300);
 assert.equal(technical.technical_analysis[1].as_of, "2026-11-16");
 assert.equal(technical.technical_analysis[1].price_basis, "원시 종가(배당·분할 미조정)");
 assert.equal(technical.technical_analysis[1].currency, "USD");
 assert.equal(technical.technical_analysis[1].indicators.support_resistance.window_sessions, 60);
 assert.equal(technical.price_history_status[0].price_basis, "원시 종가(배당·분할 미조정)");
 assert.deepEqual(agentRoles, ["portfolio", "macro", "synthesis", "technical_analysis"]);
 assert.equal(sectionDiagnostics(technical).find(item=>item.key==="technical_analysis").status, "partial");
 const completedStage = {
   status: "ok", section_status: "completed",
   report: {...stage.report, findings: [{subject: "fixture", claim: "fixture", kind: "fact",
     evidence_ids: [sourceRow.id], confidence: "low", counterpoint: "fixture", revisit_when: "fixture"}]},
 };
 const legacy = reportSchema.parse({
   ...report, portfolio: completedStage, macro: completedStage, synthesis: completedStage,
   technical_analysis: {RKLB: {status: "missing", reason: "HTTP 429"}},
 });
 // Technical analysis missing: not complete, even with research stages done.
 assert.equal(mainReportComplete(legacy), false);
 assert.equal(reportHeadline(legacy), "부분 완료");
 assert.equal(mainReportComplete(reportSchema.parse({...legacy, macro: stage})), false);
 const partialReasons = reportSchema.parse({...legacy, complete:true,
   technical_analysis:{RKLB:{status:"ok",data_points:220}},
   partial_reasons:["거시 수집이 부분 완료: FRED 수집 실패"]});
 assert.equal(mainReportComplete(partialReasons), false);
 assert.equal(reportHeadline(partialReasons), "부분 완료");
 const preliminary = reportSchema.parse({...partialReasons, partial_reasons:[], preliminary:true});
 assert.equal(reportHeadline(preliminary), "부분 완료 · 기술적 분석 진행 중");
 const usage = reportSchema.parse({...legacy, usage:{backend:"codex",requested_models:["default"],
   response_models:[],calls:3,failed_calls:0,input_tokens:100,output_tokens:50,
   provider_cost_usd:null,accounted_cost_usd:null,unpriced_calls:3}});
 assert.ok(usageLines(usage).some(line => line.includes("비용 미측정")));
 assert.ok(usageLines(usage).some(line => line.includes("실제 응답 모델명 미확인")));
 assert.equal(legacy.portfolio_scenarios, undefined);
 const distribution = {status:"ok",sample_count:25,median:0.12,p10:-0.15,p90:0.29,loss_frequency:0.2};
 const limited = {status:"insufficient_history",sample_count:0,reason:"연속 공통 이력 36개월 / 최소 60개월"};
 const scenario = {
   version:1,status:"partial",reason:null,currency:"KRW",snapshot_as_of:at,valuation_at:at,report_as_of:at,
   coverage_pct:100,coverage_scope:"스냅샷 전체 평가금액",last_completed_month:"2026-10",
   history_months:36,history_start:"2023-10",history_end:"2026-10",history_limit:null,
   settings:{block_months:3,paths:4000,seed:2026,min_rolling_windows:24,min_bootstrap_months:[36,60,144],month_end_lag_days:7},
   assumptions:["리밸런싱 미실시"],price_sources:[],fx_source:null,
   horizons:[{months:12,return_basis:"cumulative",rolling:distribution,monte_carlo:{...distribution,sample_count:4000}},
     ...[60,120].map(months=>({months,return_basis:"cagr",rolling:limited,monte_carlo:limited}))],
 };
 const scenarioReport = reportSchema.parse({...legacy,portfolio_scenarios:scenario});
 assert.deepEqual(scenarioReport.portfolio_scenarios.horizons, scenario.horizons);
 assert.equal(scenarioReport.portfolio_scenarios.coverage_pct, 100);
 const invalidOptional = reportSchema.parse({...legacy,portfolio_scenarios:{...scenario,coverage_pct:200}});
 assert.equal(invalidOptional.portfolio_scenarios, undefined);
 assert.equal(mainReportComplete(invalidOptional), false);
 // Hosted value/weight snapshots through the local import schema:
 // value converts with labelled placeholders and a warning, weight
 // is rejected with the reason and the alternative.
 const hostedRow = {symbol:'FAMALPHA',name:'FAMALPHA',market:'NASDAQ',currency:'USD',
   asset_type:'auto',price_source:'사용자 입력',price_at:at,price_quality:'입력 기준일'};
 const valueSnapshot = snapshotSchema.parse({as_of:at,valuation_at:at,basis:'value',
   calculated_equity_value_krw:'300000',positions:[{...hostedRow,value_krw:'300000',weight_pct:100}]});
 assert.deepEqual(valueSnapshot.positions.map(p=>[p.quantity,p.price,p.value_krw,p.weight_pct]),
   [[1,300000,300000,100]]);
 assert.equal(valueSnapshot.positions[0].price_quality,'수량·가격 미확인');
 assert.ok(valueSnapshot.warnings.some(warning=>warning.includes('자리표시자')));
 assert.throws(()=>snapshotSchema.parse({as_of:at,valuation_at:at,basis:'weight',
   calculated_equity_value_krw:null,positions:[{...hostedRow,value_krw:null,weight_pct:100}]}),
   /비중만 있는 호스팅 스냅샷은 로컬 포트폴리오로 가져올 수 없습니다/);
 const risk = {months:1,start:"2026-09",end:"2026-10",cumulative_return:-.145,annualized_volatility:null,
   max_drawdown:-.145,peak_month:"2026-09",trough_month:"2026-10",worst_month:"2026-10",worst_month_return:-.145,
   local_contribution:-.1,fx_contribution:-.05,interaction_contribution:.005,
   holdings:[{symbol:"TEST",currency:"USD",weight:1,local_return:-.1,fx_return:-.05,krw_return:-.145,contribution:-.145}]};
 const withHistory = historical_risk=>reportSchema.parse({...report,portfolio_scenarios:{...scenario,historical_risk}}).portfolio_scenarios;
 assert.deepEqual(withHistory([risk]).historical_risk,[risk]);
 const drawdown={recovery_month:null,holdings:[{symbol:"TEST",peak_weight:1,krw_return:-.145,contribution:-.145}]};
 assert.deepEqual(withHistory([{...risk,drawdown}]).historical_risk[0].drawdown,drawdown);
 assert.equal(withHistory([{...risk,drawdown:{...drawdown,holdings:[]}}]).historical_risk[0].cumulative_return,-.145);
 assert.equal(withHistory([{...risk,max_drawdown:1}]).historical_risk,undefined);
 assert.deepEqual(withHistory([{...risk,start:"bad"}]).horizons,scenario.horizons);
 const review = {status:"ok",basis:"priced",as_of:at,top_three_pct:100,usd_pct:100,hhi:1,effective_holdings:1,
   coverage_pct:{issuer:100,macro_link:0,both:0,technical:100},notes:[],topic_gaps:[],
   usd_shocks:[{price_pct:-10,fx_pct:-5,portfolio_pct:-14.5}],
   holdings:[{symbol:"TEST",currency:"USD",weight_pct:100,isolated_loss_pct:-10,issuer:true,macro_link:false,
     technical:true,monitor:{text:"다음 확인",evidence_ids:["Efixture"]}}]};
 const deep = reportSchema.parse({...report,research_v2:{companies:[],portfolio_review:review}}).research_v2;
 assert.equal(portfolioReviewSchema.parse(deep.portfolio_review).usd_shocks[0].portfolio_pct,-14.5);
 assert.throws(()=>portfolioReviewSchema.parse({...review,usd_pct:101}));
 assert.equal(portfolioReviewSchema.parse({status:"unavailable",reason:"일부 종목 재분석"}).status,"unavailable");
 console.log('Frontend contracts passed');
} finally {fs.rmSync(temp,{force:true});}
