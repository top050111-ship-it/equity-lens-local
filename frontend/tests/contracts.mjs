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
 const {portfolioReviewSchema,agentRoles,reportSchema,snapshotSchema,mainReportComplete,reportHeadline,usageLines,sectionDiagnostics,packetSchema,prepareImportPacket,labels,formattedAt,won,researchMissingItems,groupPartialReasons,sectionStatusLabel,TECHNICAL_ANALYSIS_DISCLAIMER,collectionDiagnosticLines,crossReviewDiagnosticLines,sourceNatureLabel,collectionStatusSchema,crossReviewDiagnosticSchema}=await import(pathToFileURL(temp));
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
 const grouped = groupPartialReasons([
   "QNT: Yahoo chart 시세 실패 (HTTP 429)",
   "QNT: Yahoo chart 시세 실패 (HTTP 429)",
   "KRW=X: Yahoo chart 시세 실패 (HTTP 429)",
   "QNT: Yahoo RSS 뉴스 실패 (HTTP 429)",
   "^HSI: 수집 실패 (Yahoo RSS 뉴스 실패 포함)",
   "기업 분석 실패: Codex 사용량 제한",
 ]);
 assert.deepEqual(grouped.map(group=>[group.key,group.reasons.length]),
   [["prices",1],["fx",1],["news",1],["macro",1],["analysis",1]]);
 const preliminary = reportSchema.parse({...partialReasons, partial_reasons:[], preliminary:true});
 assert.equal(reportHeadline(preliminary), "부분 완료 · 기술적 분석 진행 중");
 // The panel's all-complete statement must share the same gate as the
 // headline, rather than using only section rows from a legacy report.
 const panelSource = fs.readFileSync(path.join(root,"src/components/research-console.tsx"),"utf8");
 assert.match(panelSource,/!missing\.length && mainReportComplete\(report\) && \(/);
 assert.equal(mainReportComplete(preliminary), false);

 const usage = reportSchema.parse({...legacy, usage:{backend:"codex",requested_models:["default"],
   response_models:[],calls:3,failed_calls:0,input_tokens:100,output_tokens:50,
   provider_cost_usd:null,accounted_cost_usd:null,unpriced_calls:3}});
 assert.ok(usageLines(usage).some(line => line.includes("비용 미측정")));
 assert.ok(usageLines(usage).some(line => line.includes("실제 응답 모델명 미확인")));
 assert.equal(legacy.portfolio_scenarios, undefined);
 const distribution = {status:"ok",sample_count:25,median:0.12,p10:-0.15,p90:0.29,loss_frequency:0.2};
 const limited = {status:"insufficient_history",sample_count:0,reason:"연속 공통 이력 36개월 / 최소 60개월"};
 const scenario = {
   version:2,status:"partial",reason:null,currency:"KRW",snapshot_as_of:at,valuation_at:at,report_as_of:at,
   coverage_pct:100,coverage_scope:"스냅샷 전체 평가금액",last_completed_month:"2026-10",
   history_months:36,history_start:"2023-10",history_end:"2026-10",history_limit:null,
   settings:{min_rolling_windows:24,month_end_lag_days:7},
   assumptions:["리밸런싱 미실시"],price_sources:[],fx_source:null,
   horizons:[{months:12,return_basis:"cumulative",rolling:distribution},
     ...[60,120].map(months=>({months,return_basis:"cagr",rolling:limited}))],
 };
 const scenarioReport = reportSchema.parse({...legacy,portfolio_scenarios:scenario});
 assert.deepEqual(scenarioReport.portfolio_scenarios.horizons, scenario.horizons);
 assert.equal(scenarioReport.portfolio_scenarios.coverage_pct, 100);
 const legacyScenario = reportSchema.parse({...legacy, portfolio_scenarios:{...scenario, version:1,
   assumptions:["몬테카를로 모의 결과"], settings:{...scenario.settings, paths:4000},
   horizons:scenario.horizons.map(row=>({...row, monte_carlo:distribution}))}}).portfolio_scenarios;
 assert.deepEqual(legacyScenario.horizons, scenario.horizons);
 assert.deepEqual(legacyScenario.settings, scenario.settings);
 assert.deepEqual(legacyScenario.assumptions, []);
 const invalidOptional = reportSchema.parse({...legacy,portfolio_scenarios:{...scenario,coverage_pct:200}});
 assert.equal(invalidOptional.portfolio_scenarios, undefined);
 assert.equal(mainReportComplete(invalidOptional), false);
 // Hosted value/weight snapshots through the local import schema:
 // value converts with labelled placeholders and a warning, weight
 // is rejected with the reason and the alternative.
 const hostedRow = {symbol:'FAMALPHA',name:'FAMALPHA',market:'NASDAQ',currency:'USD',
   asset_type:'auto',price_source:'사용자 입력',price_at:at,price_quality:'입력 기준일'};
 const refreshedSnapshot = snapshotSchema.parse({as_of:at,valuation_at:at,calculated_equity_value_krw:"300000",
   valuation_status:"reference_only",fx_refresh_status:"failed",
   fx:{midRate:1500,validFrom:at,validUntil:null,source:"사용자 입력"},
   positions:[{...hostedRow,quantity:2,price:100,value_krw:300000,price_refresh_status:"failed"}]});
 assert.equal(refreshedSnapshot.valuation_status,"reference_only");
 assert.equal(refreshedSnapshot.fx_refresh_status,"failed");
 assert.equal(refreshedSnapshot.fx.midRate,1500);
 assert.equal(refreshedSnapshot.positions[0].price_refresh_status,"failed");
 assert.equal(snapshotSchema.parse({...refreshedSnapshot,
   fx_refresh_status:"completed_close"}).fx_refresh_status,"completed_close");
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
 // --- Report rendering contracts (data layer; no DOM renderer here) ---
 // A finding must cite a source the report actually carries: unknown,
 // empty and duplicated evidence bindings are rejected at parse time,
 // so the console can never render a claim whose 근거 button is dead.
 const finding = evidence_ids => ({...completedStage,
   report: {...completedStage.report,
     findings: [{...completedStage.report.findings[0], evidence_ids}]}});
 assert.throws(()=>reportSchema.parse({...report, portfolio: finding(['Emissing'])}),
   /주장에 연결된 출처를 찾을 수 없습니다/);
 assert.throws(()=>reportSchema.parse({...report, portfolio: finding([])}));
 assert.throws(()=>reportSchema.parse({...report,
   sources: [sourceRow, {...sourceRow, title: 'duplicate id'}]}),
   /출처 ID가 중복됩니다/);
 // complete=true cannot paper over a failed stage.
 assert.throws(()=>reportSchema.parse({...legacy, complete: true, macro: stage}),
   /완료 상태가 일치하지 않습니다/);
 // Headline states: all stages failed is a failure, not "부분 완료";
 // a fully completed report (technical included) reads as complete.
 assert.equal(reportHeadline(reportSchema.parse(report)), "분석 실패");
 const fullyComplete = reportSchema.parse({...legacy, complete: true,
   technical_analysis: {RKLB: {status: "ok", data_points: 220}}});
 assert.equal(mainReportComplete(fullyComplete), true);
 assert.equal(reportHeadline(fullyComplete), "보고서 완료");
 // Attempted-empty macro link (model+review finished, no link) is a
 // completed stage; a usage-limited link stage is not.
 const emptyLink = reportSchema.parse({...legacy, complete: true,
   synthesis: {...stage, section_status: "completed"},
   technical_analysis: {RKLB: {status: "ok", data_points: 220}},
   research_v2: {companies: [{symbol: "RKLB", status: "ok", macro_status: "failed",
     macro_failure_code: "EMPTY_SYNTHESIS", macro_links: []}]}});
 assert.equal(mainReportComplete(emptyLink), true);
 assert.equal(reportHeadline(emptyLink), "보고서 완료");
 const limitedLink = reportSchema.parse({...legacy, complete: false,
   synthesis: {...stage, section_status: "failed"},
   technical_analysis: {RKLB: {status: "ok", data_points: 220}},
   research_v2: {companies: [{symbol: "RKLB", status: "ok", macro_status: "failed",
     macro_failure_code: "CODEX_USAGE_LIMIT", macro_links: []}]}});
 assert.equal(mainReportComplete(limitedLink), false);
 // macro_status "ok" with no verified links, and a failed company
 // stage, are inconsistent with complete (backend gate parity).
 assert.throws(()=>reportSchema.parse({...legacy, complete: true,
   technical_analysis: {RKLB: {status: "ok", data_points: 220}},
   research_v2: {companies: [{symbol: "RKLB", status: "ok",
     macro_status: "ok", macro_links: []}]}}),
   /완료 상태가 일치하지 않습니다/);
 assert.throws(()=>reportSchema.parse({...legacy, complete: true,
   technical_analysis: {RKLB: {status: "ok", data_points: 220}},
   research_v2: {companies: [{symbol: "RKLB", status: "failed",
     macro_status: "failed", macro_failure_code: "EMPTY_SYNTHESIS",
     macro_links: []}]}}),
   /완료 상태가 일치하지 않습니다/);
 // The import boundary preserves the structured missing-item category
 // despite the display schema's string transformation. Price-history
 // arrays (JSON POST shape) retain cache metadata and nullable symbols.
 const coverage = {section:"coverage",symbol:"RKLB",reason:"미충족 주제: risk"};
 const imported = prepareImportPacket({report:{...fullyComplete,
   missing_items:[coverage],diagnostics:{missing_items:[coverage]},
   price_history_status:{RKLB:{status:"ok",symbol:"RKLB",yahoo_symbol:null,
     data_points:220,cached:true,cache_age_seconds:3600,
     cache_fetched_at:at,warnings:["TTL 안 시세 캐시 사용"]}}}}).report;
 assert.deepEqual(imported.missing_items,["RKLB: 미충족 주제: risk"]);
 assert.deepEqual(imported.missing_items_detail,[{...coverage,field:"report",index:0},
   {...coverage,field:"diagnostics",index:0}]);
 assert.deepEqual(imported.price_history_status[0].warnings,["TTL 안 시세 캐시 사용"]);
 assert.equal(imported.price_history_status[0].cache_age_seconds,3600);
 assert.equal(imported.price_history_status[0].yahoo_symbol,null);
 assert.equal(mainReportComplete(imported),true);
 assert.deepEqual(prepareImportPacket({report:imported}).report,imported);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   missing_items:[...Array.from({length:200},()=>coverage),"genuine missing"]}}), /최대 200개/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   price_history_status:{RKLB:{symbol:"RKLB",status:null}}}}), /가격 이력 진단/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   price_history_status:{RKLB:{symbol:"SPCX",status:"ok"}}}}), /가격 이력 진단/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   missing_items:[{section:"macro",reason:123}]}}), /누락 진단 항목/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   price_history_status:{RKLB:{symbol:"RKLB",status:"missing",currency:123}}}}), /가격 이력 진단/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   warnings:[...Array.from({length:300},()=>"정보"),"수집 실패"]}}), /최대 300개/);
 assert.throws(()=>prepareImportPacket({report:{...fullyComplete,
   diagnostics:{collection_status:{status:"unknown",entries:[]}}}}), /진단 형식/);
 const collision = prepareImportPacket({report:{...fullyComplete,
   missing_items:[coverage,"RKLB: 미충족 주제: risk"]}}).report;
 assert.equal(collision.missing_items_detail.length,1);
 assert.equal(collision.missing_items_detail[0].index,0);
 assert.equal(collision.missing_items.length,2);
 assert.equal(mainReportComplete(prepareImportPacket({report:{...fullyComplete,
   diagnostics:{section_status:{macro:{status:"partial"}}}}}).report),false);
 // Section diagnostics render in display order with Korean labels and
 // keep each section's own status/reason/missing items.
 const mixed = reportSchema.parse({...report,
   portfolio: {...completedStage, section_status: "partial",
     reason: "일부 종목 자료 부족", missing_items: ["SYNETF 공시"]},
   macro: stage, synthesis: completedStage});
 assert.deepEqual(sectionDiagnostics(mixed).map(row=>[row.key,row.label,row.status]), [
   ["portfolio","포트폴리오 분석가","partial"],
   ["macro","글로벌 거시 분석가","failed"],
   ["synthesis","종합 리서치 편집자","completed"],
 ]);
 assert.equal(sectionDiagnostics(mixed)[0].reason, "일부 종목 자료 부족");
 assert.deepEqual(sectionDiagnostics(mixed)[0].missing_items, ["SYNETF 공시"]);
 assert.deepEqual(["completed","partial","failed"].map(sectionStatusLabel),
   ["완료","부분 완료","실패"]);
 assert.deepEqual(agentRoles.map(role=>labels[role].tab),
   ["기업·포트폴리오","거시경제","종합 판단","기술적 분석"]);
 // Missing items from every layer are merged once, in first-seen order.
 const missing = reportSchema.parse({...mixed,
   partial_reasons: ["거시 수집 부분 완료"], missing_items: ["SYNETF 공시"],
   diagnostics: {missing_items: ["가격 이력 부족"]}});
 assert.deepEqual(researchMissingItems(missing),
   ["거시 수집 부분 완료","SYNETF 공시","가격 이력 부족"]);
 const checklist = reportSchema.parse({...missing, missing_items: ["QNT: 미충족 주제: 하방 위험"],
   missing_items_detail: [{field:"report",index:0,section:"coverage",symbol:"QNT",reason:"미충족 주제: 하방 위험"}],
   checklist_items: [{section:"coverage",symbol:"QNT",reason:"미충족 주제: 하방 위험"}]});
 assert.deepEqual(researchMissingItems(checklist), ["거시 수집 부분 완료","가격 이력 부족","SYNETF 공시"]);
 assert.equal(checklist.checklist_items[0].symbol, "QNT");
 // Usage lines: a measured local cost is shown as measured (not
 // 미측정), and no usage record at all stays explicitly unmeasured.
 const localUsage = reportSchema.parse({...legacy, usage: {backend: "ollama",
   requested_models: ["qwen3:4b"], response_models: ["qwen3:4b"], calls: 2,
   failed_calls: 0, input_tokens: 10, output_tokens: 5,
   provider_cost_usd: "0", accounted_cost_usd: null, unpriced_calls: 0}});
 assert.ok(usageLines(localUsage).some(line=>line.includes("로컬 실행, 제공자 요금 없음")));
 assert.ok(!usageLines(localUsage).some(line=>line.includes("비용 미측정")));
 assert.deepEqual(usageLines(reportSchema.parse(report)),
   ["모델 호출 기록이 없어 사용량을 측정할 수 없습니다 (미측정)."]);
 // Display formatting is pinned to KST and Korean grouping, and the
 // technical disclaimer never reads as a buy/sell recommendation.
 assert.equal(formattedAt(at), "11. 16. 09:00 KST");
 assert.equal(formattedAt(null), "기록 없음");
 assert.equal(won(1234567.6), "₩1,234,568");
 assert.match(TECHNICAL_ANALYSIS_DISCLAIMER, /매수·매도 추천이 아닙니다/);
 // An import packet with neither snapshot nor report is refused.
 assert.throws(()=>packetSchema.parse({}), /포트폴리오 또는 보고서가 필요합니다/);
 // --- New backend diagnostics fields (collection_status etc.) ---
 // They must survive parsing typed (not be stripped as unknown keys),
 // render through the diagnostic-line helpers, and reject drift;
 // older reports without them still parse (every fixture above).
 const collection = {status:"partial",sources:3,
   summary:{success:1,partial:1,failed:1},
   entries:[
     {scope:"portfolio",symbol:"TEST",provider:"SEC",status:"success",reason:"자료 확보",warning:null,sources:2},
     {scope:"portfolio",symbol:"TEST",provider:"뉴스",status:"partial",reason:"일부 피드 실패",warning:"일부 피드 실패",sources:1},
     {scope:"macro",symbol:null,provider:"FRED",status:"failed",reason:"수집 실패: timeout",warning:"timeout",sources:0}]};
 const diagnosed = reportSchema.parse({...legacy, complete:true,
   technical_analysis:{RKLB:{status:"ok",data_points:220}},
   collection_status:collection,
   research_v2:{collection_status:collection,quality:{companies:1},
     companies:[{symbol:"TEST",asset_type:"company",status:"ok",macro_status:"ok",
       collection_status:collection.entries.slice(0,2),
       cross_review_diagnostic:{status:"empty",comparison_count:0,checked_links:1,
         rejected:[{link_index:0,reason_code:"issuer_not_official",reason:"공식 primary 아님"}],
         empty_reasons:["기업 관측이 공식 primary 자료로 확인되지 않습니다."]},
       synthesis_selection_audit:[
         {side:"portfolio",selected:true,subject:"TEST · 성장"},
         {side:"macro",selected:false,subject:"금리",exclusion_reason:"문맥 예산 초과"}],
       quality_audit:[{accepted:true,confidence:"medium",
         confidence_reason:"공식 자료 또는 그 기반 계산을 인용"}],
       macro_links:[{subject:"TEST 연결",claim:"조건부",kind:"scenario",
         evidence_ids:[sourceRow.id],confidence:"low",
         confidence_reason:"조건부 시나리오라 낮게 평가",
         counterpoint:"반대",revisit_when:"다음 공시"}]}]}});
 assert.deepEqual(diagnosed.collection_status, collection);
 assert.equal(diagnosed.research_v2.companies[0].cross_review_diagnostic.rejected[0].reason_code,
   "issuer_not_official");
 assert.equal(diagnosed.research_v2.companies[0].quality_audit[0].confidence_reason,
   "공식 자료 또는 그 기반 계산을 인용");
 assert.equal(diagnosed.research_v2.companies[0].macro_links[0].confidence_reason,
   "조건부 시나리오라 낮게 평가");
 // Unknown extra keys pass through instead of being stripped.
 assert.equal(collectionStatusSchema.parse({...collection,future_field:1}).future_field,1);
 assert.deepEqual(collectionDiagnosticLines(diagnosed), [
   "수집 상태 부분 완료 · 성공 1 · 부분 1 · 실패 1 · 출처 3개",
   "TEST · 뉴스 부분: 일부 피드 실패",
   "FRED 실패: 수집 실패: timeout",
 ]);
 assert.deepEqual(crossReviewDiagnosticLines(diagnosed), [
   "TEST 기업·거시 대조 없음 · 기업 관측이 공식 primary 자료로 확인되지 않습니다.",
   "TEST 종합 근거 선택 제외 1건: 문맥 예산 초과",
 ]);
 // No diagnostics fields (older report): no lines, no crash.
 assert.deepEqual(collectionDiagnosticLines(reportSchema.parse(report)), []);
 assert.deepEqual(crossReviewDiagnosticLines(reportSchema.parse(report)), []);
 // Partial collection cannot headline as complete.
 assert.equal(mainReportComplete(diagnosed), false);
 assert.equal(reportHeadline(diagnosed), "부분 완료");
 // Drift in the new fields is rejected, not silently dropped.
 assert.throws(()=>reportSchema.parse({...report,
   collection_status:{...collection,status:"done"}}));
 assert.throws(()=>reportSchema.parse({...report,
   research_v2:{companies:[{symbol:"TEST",
     cross_review_diagnostic:{status:"matched"}}]}}));
 assert.throws(()=>crossReviewDiagnosticSchema.parse(
   {status:"empty",empty_reasons:"없음"}));
 // Source-nature labels mirror backend research_render.source_nature.
 assert.equal(sourceNatureLabel({kind:"financial",primary:true,
   content_scope:"공식 6-K 미감사 연결 중간재무표"}),
   "공식 공시 중간재무표 수치 · primary");
 assert.equal(sourceNatureLabel({kind:"financial",primary:true}),
   "공식 재무 API 수치 · primary");
 assert.equal(sourceNatureLabel({kind:"calculation",primary:false}),
   "코드 계산(공식 발표 지표 아님) · non-primary");
 assert.equal(sourceNatureLabel({kind:"indicator"}),
   "공식 지표 시계열 · primary 미표시");
 assert.equal(sourceNatureLabel({kind:"filing_index",primary:true,
   content_scope:"접수 사실만"}),
   "공식 공시 접수 목록(제목·접수 사실만, 본문 아님) · primary");
 assert.equal(sourceNatureLabel({kind:"news",primary:false}),
   "보도·RSS 제목 요약(원문 미확인) · non-primary");
 assert.equal(sourceNatureLabel({kind:"mystery"}),
   "출처 성격 미확인 · primary 미표시");
 // A user-supplied URL excerpt is never labelled official primary,
 // even as a filing_excerpt with primary:true (backend wording).
 assert.equal(sourceNatureLabel({kind:"filing_excerpt",primary:true,
   provider:"사용자 지정 공식문서"}),
   "사용자 지정 URL 발췌(공식 여부 미확인) · primary 미확인(사용자 지정 URL)");
 assert.equal(sourceNatureLabel({kind:"filing_excerpt",primary:true,
   provider:"SEC EDGAR"}),
   "공식 공시·회사 발표 본문 발췌 · primary");
 // Title/summary scope wins over the excerpt kind, as in the backend.
 assert.equal(sourceNatureLabel({kind:"filing_excerpt",primary:true,
   provider:"SEC EDGAR",content_scope:"제목·요약"}),
   "보도·RSS 제목 요약(원문 미확인) · primary");
 // Source primary/content_scope survive parsing typed.
 const natured = reportSchema.parse({...report,sources:[
   {...sourceRow,kind:"news",primary:false,content_scope:"제목·요약"}]});
 assert.equal(natured.sources[0].primary,false);
 assert.equal(sourceNatureLabel(natured.sources[0]),
   "보도·RSS 제목 요약(원문 미확인) · non-primary");
 console.log('Frontend contracts passed');
} finally {fs.rmSync(temp,{force:true});}
