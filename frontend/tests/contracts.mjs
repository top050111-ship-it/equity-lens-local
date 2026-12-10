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
 const {agentRoles,reportSchema,snapshotSchema,mainReportComplete,sectionDiagnostics}=await import(pathToFileURL(temp));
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
     VOO: {status:"ok",data_points:220,as_of:"2026-11-16",indicators:{rsi_14:52}},
   },
   diagnostics: {missing_items:[{section:"technical_analysis",symbol:"RKLB",reason:"관측 부족"}]},
 });
 assert.deepEqual(technical.technical_analysis.map(row=>[row.symbol,row.status]),[
   ["RKLB","failed"],["VOO","completed"],
 ]);
 assert.deepEqual(technical.diagnostics.missing_items, ["RKLB: 관측 부족"]);
 assert.equal(technical.warnings.length, 300);
 assert.equal(technical.technical_analysis[1].as_of, "2026-11-16");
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
 assert.equal(mainReportComplete(legacy), true);
 assert.equal(mainReportComplete(reportSchema.parse({...legacy, macro: stage})), false);
 console.log('Frontend contracts passed (13 assertions)');
} finally {fs.rmSync(temp,{force:true});}
