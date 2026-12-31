import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { ACCOUNT_EXPORT_MAX_BYTES, parsePortfolioFile, parsePortfolioFileDetailed, samePortfolio,
         seoulDate, validatePortfolio } from "../src/hosted/portfolio-input.ts";
import { DeviceVault } from "../src/hosted/vault.ts";
import { emptyManualPosition, manualPortfolioDirty } from "../src/components/manual-portfolio-state.ts";

const csv = "market,symbol,currency,as_of,value_krw,account\r\nNASDAQ,FAMALPHA,USD,2025-02-01,100000,\"private, fixture\"\r\n";

test("CSV and legacy snapshot project only whitelisted values", () => {
  const result = parsePortfolioFile(csv, "fixture.csv");
  assert.deepEqual(result, {basis: "value", as_of: "2025-02-01", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "auto", value_krw: "100000"},
  ]});
  const legacy = parsePortfolioFile(JSON.stringify({snapshot: {as_of: "2025-02-01T09:00:00+09:00",
    fx: {midRate: 1400}, positions: [{symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", quantity: 2, price: 12,
      private: "original transaction reference"}]}}), "legacy.json");
  assert.equal(legacy.fx, "1400");
  assert.equal(legacy.basis, "priced");
  assert.doesNotMatch(JSON.stringify(legacy), /private|transaction/);
  assert.throws(() => parsePortfolioFile(csv.replace("USD", "KRW"), "fixture.csv"), /일치/);
  assert.throws(() => parsePortfolioFile(csv.replace("2025-02-01", "2025-02-30"), "fixture.csv"), /기준일/);
  assert.throws(() => validatePortfolio({...result, basis: "weight", positions: [{...result.positions[0], weight_pct: "75"}]}), /100%/);
});

test("vault keeps ciphertext per account and locks after inactivity", async () => {
  const values = new Map();
  const storage = {getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)};
  const alice = new DeviceVault("account-a", storage, () => {}, 25);
  const bob = new DeviceVault("account-b", storage);
  const phrase = "synthetic phrase only";
  const fake = "mock-fred-fixturePrivate";
  await alice.save(fake, phrase);
  assert.equal(alice.checkFixture(), true);
  assert.doesNotMatch(values.get(alice.slot), /fixturePrivate|synthetic phrase|mock-fred/);
  assert.equal(bob.exists, false);
  alice.lock();
  assert.throws(() => alice.checkFixture(), /해제/);
  values.set(bob.slot, values.get(alice.slot));
  await assert.rejects(bob.unlock(phrase), /암호 문구/);
  await assert.rejects(alice.unlock("a different phrase"), /암호 문구/);
  await alice.unlock(phrase);
  assert.equal(alice.unlocked, true);
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(alice.unlocked, false);
  alice.remove();
  assert.equal(alice.exists, false);
});

test("account export restores through the same import (round trip)", () => {
  const data = {basis: "priced", as_of: "2025-02-01", fx: "1400", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "fund", quantity: "2", price: "12.5"},
    {symbol: "010009", market: "KOSPI", currency: "KRW", asset_type: "auto", quantity: "10", price: "70000"},
  ]};
  // Shape of GET /account/export: {portfolio: {revision, data}, reports, jobs}.
  const exported = JSON.stringify({portfolio: {revision: "11111111-1111-4111-8111-111111111111", data},
    reports: [{id: "r1"}], jobs: []});
  const restored = parsePortfolioFileDetailed(exported, "equity-lens-account.json");
  assert.deepEqual(restored.portfolio, data);
  assert.ok(restored.warnings.some(warning => warning.includes("보고서와 작업 기록은 복원되지 않습니다")));
  // An export without a saved portfolio fails loudly, not silently.
  assert.throws(() => parsePortfolioFile(JSON.stringify({portfolio: null, reports: [], jobs: []}),
    "equity-lens-account.json"), /저장된 포트폴리오가 없습니다/);
});

test("account export over 256KB restores; over the finite ceiling is rejected", () => {
  const data = {basis: "value", as_of: "2025-02-01", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "auto", value_krw: "100000"},
  ]};
  // Report bodies push a real export past 256KB after a few reports;
  // the portfolio inside must still restore, with the existing
  // warning that reports and jobs are not restored.
  const body = "합성 보고서 본문 ".repeat(4_000);
  const exported = JSON.stringify({portfolio: {revision: "r", data},
    reports: Array.from({length: 5}, (_, i) => ({id: `r${i}`, markdown: body})), jobs: []});
  assert.ok(new TextEncoder().encode(exported).length > 262_144);
  const restored = parsePortfolioFileDetailed(exported, "equity-lens-account.json");
  assert.deepEqual(restored.portfolio, data);
  assert.ok(restored.warnings.some(warning => warning.includes("보고서와 작업 기록은 복원되지 않습니다")));
  // The ceiling is finite: an export past 12MB is explicitly refused.
  const oversized = JSON.stringify({portfolio: {revision: "r", data},
    reports: [{id: "r1", markdown: "x".repeat(ACCOUNT_EXPORT_MAX_BYTES)}], jobs: []});
  assert.throws(() => parsePortfolioFile(oversized, "equity-lens-account.json"), /12MB/);
  // A bare portfolio file keeps the 256KB limit: the larger ceiling
  // is for the account-export shape only.
  const padded = JSON.stringify({...data, padding: "x".repeat(300_000)});
  assert.throws(() => parsePortfolioFile(padded, "portfolio.json"), /256KB/);
});

test("manual portfolio first visit is not dirty until edited", () => {
  // Nothing saved: the form opens on one empty row, which is the
  // baseline rather than an unsaved change.
  const unsaved = {revision: null, positions: [], usd_krw: null, quote_at: null};
  const initial = [emptyManualPosition()];
  assert.equal(manualPortfolioDirty(initial, unsaved, "", "", ""), false);
  const typed = [{...emptyManualPosition(), symbol: "FAMALPHA", quantity: "2", price: "12"}];
  assert.equal(manualPortfolioDirty(typed, unsaved, "", "", ""), true);
  // Clearing back to the initial empty row clears dirty again.
  assert.equal(manualPortfolioDirty([emptyManualPosition()], unsaved, "", "", ""), false);
  assert.equal(manualPortfolioDirty(initial, unsaved, "1400", "", ""), true);
  assert.equal(manualPortfolioDirty([...initial, emptyManualPosition()], unsaved, "", "", ""), true);
  // A saved portfolio is likewise clean until a field actually changes.
  const saved = {revision: "r", positions: typed, usd_krw: "1400", quote_at: "2025-02-01T00:00:00+00:00"};
  assert.equal(manualPortfolioDirty(typed, saved, "1400", "2025-02-01T09:00", "2025-02-01T09:00"), false);
  assert.equal(manualPortfolioDirty([{...typed[0], quantity: "3"}], saved, "1400",
    "2025-02-01T09:00", "2025-02-01T09:00"), true);
});

test("hosted report JSON snapshot restores, including float weights", () => {
  const report = JSON.stringify({id: "r1", revision: "x", basic: {as_of: "2025-02-01T00:00:00+00:00"},
    snapshot: {as_of: "2025-02-01T00:00:00+00:00", valuation_at: "2025-02-01T00:00:00+00:00", basis: "weight",
      positions: [
        {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "auto", value_krw: null, weight_pct: 33.3333333333},
        {symbol: "FAMBETA", market: "NYSE", currency: "USD", asset_type: "auto", value_krw: null, weight_pct: 33.3333333333},
        {symbol: "010009", market: "KOSPI", currency: "KRW", asset_type: "auto", value_krw: null, weight_pct: 33.3333333333},
      ]}});
  const restored = parsePortfolioFileDetailed(report, "equity-lens-report.json");
  assert.equal(restored.portfolio.basis, "weight");
  assert.equal(restored.portfolio.as_of, "2025-02-01");
  const total = restored.portfolio.positions.reduce((sum, row) => sum + Number(row.weight_pct), 0);
  assert.ok(Math.abs(total - 100) < 1e-9);
  assert.ok(restored.warnings.some(warning => warning.includes("미세 조정")));
});

test("silent downgrade becomes a warning; no fallback is an error", () => {
  // USD quantity/price without a rate, but with KRW values: the import
  // must say quantity/price are being discarded.
  const downgraded = parsePortfolioFileDetailed(JSON.stringify({as_of: "2025-02-01", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", quantity: 2, price: 12, value_krw: 33600},
  ]}), "local.json");
  assert.equal(downgraded.portfolio.basis, "value");
  assert.ok(downgraded.warnings.some(warning => warning.includes("수량과 가격은 반영되지 않습니다")));
  // Without any fallback field it refuses instead of dropping data.
  assert.throws(() => parsePortfolioFile(JSON.stringify({as_of: "2025-02-01", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", quantity: 2, price: 12},
  ]}), "local.json"), /환율이 없어/);
});

test("valuation date is the Korean calendar date, not the UTC slice", () => {
  // 2025-01-31T16:30Z is 2025-02-01 01:30 in Seoul; slicing the UTC
  // date would shift the valuation date back a day.
  const parsed = parsePortfolioFile(JSON.stringify({snapshot: {
    valuation_at: "2025-01-31T16:30:00Z", fx: {midRate: 1400},
    positions: [{symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", quantity: 2, price: 12}]}}),
    "legacy.json");
  assert.equal(parsed.as_of, "2025-02-01");
  assert.equal(seoulDate(new Date("2025-01-31T16:30:00Z")), "2025-02-01");
  assert.equal(seoulDate(new Date("2025-02-01T14:59:00Z")), "2025-02-01");
});

test("dirty comparison ignores key order and empty optional fields", () => {
  const saved = {basis: "priced", as_of: "2025-02-01", fx: "1400", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "auto", quantity: "2", price: "12"}]};
  const retyped = {positions: [{price: "12", quantity: "2", asset_type: "auto", currency: "USD",
    market: "NASDAQ", symbol: "FAMALPHA", value_krw: ""}], fx: "1400", as_of: "2025-02-01", basis: "priced"};
  assert.equal(samePortfolio(saved, retyped), true);
  const edited = {...saved, positions: [{...saved.positions[0], quantity: "3"}]};
  assert.equal(samePortfolio(saved, edited), false);
});

// There is no DOM test renderer in this repo, so the tab-roundtrip and
// warning wiring are pinned structurally: draft/preview/invite state
// must live in the workspace (above the unmounting tab panels), the
// panel must show dirty instead of a stale "저장됨", and generating a
// report while dirty must ask first.
test("draft state survives tab switches and dirty generation warns", () => {
  const read = name => fs.readFileSync(new URL(`../src/hosted/${name}`, import.meta.url), "utf8");
  const main = read("main.tsx"), panel = read("portfolio-panel.tsx"), admin = read("admin.tsx");
  assert.match(main, /const \[draft, setDraft\]/);
  assert.match(main, /const \[preview, setPreview\]/);
  assert.match(main, /const \[invite, setInvite\]/);
  assert.match(main, /beforeunload/);
  assert.match(main, /requestLogout/);
  assert.doesNotMatch(panel, /useState<Portfolio>/);
  assert.match(panel, /저장되지 않은 변경 있음/);
  assert.match(panel, /confirmGenerate/);
  assert.match(panel, /저장하고 생성/);
  assert.doesNotMatch(admin, /const \[(?:code|email), set(?:Code|Email)\]/);
  assert.match(admin, /다시 표시할 수 없습니다/);
});

// PR 4: hosted API responses are minimally validated before the UI
// trusts them, both apps render inside an error boundary, initial
// load failures offer a retry, and duplicate submits are guarded.
import { validAdminState, validInvite, validJobList, validReportList,
         validSavedPortfolio, validSavedReport, validSession,
         validTerms } from "../src/hosted/client.ts";

test("hosted API validators accept real shapes and reject drift", () => {
  assert.equal(validSession({state: "login", terms_version: "v1", consent_required: false, account_exists: true, blocked: false}), true);
  assert.equal(validSession({state: "login", terms_version: "v1", consent_required: true, account_exists: true, blocked: true}), true);
  assert.equal(validSession({state: "invitation", terms_version: "v1", consent_required: true, account_exists: false, blocked: false}), true);
  assert.equal(validSession({state: "login", terms_version: "v1", consent_required: true, account_exists: true}), false);
  assert.equal(validSession({state: "login", terms_version: "v1", consent_required: true}), false);
  assert.equal(validSession({state: "consent", terms_version: "v1", account_id: "a", backup_retention_days: 7}), true);
  assert.equal(validSession({state: "data_rights", terms_version: "v1", account_id: "a", backup_retention_days: 7}), true);
  assert.equal(validSession({state: "data_rights", terms_version: "v1"}), false);
  assert.equal(validSession({state: "consent", terms_version: "v1"}), false);
  assert.equal(validSession({state: "login"}), false);
  assert.equal(validSession({state: "authenticated", account_id: "a",
    email: "a@example.test", role: "member", backup_retention_days: 7,
    quota: {day_jobs: 1, month_jobs: 2},
    analysis_limits: {deep_symbols: 5, summary_calls: 3, deep_calls: 9}}), true);
  // analysis_limits inner fields are printed unconditionally.
  assert.equal(validSession({state: "authenticated", account_id: "a",
    email: "a@example.test", role: "member", backup_retention_days: 7,
    quota: {day_jobs: 1, month_jobs: 2}, analysis_limits: {}}), false);
  assert.equal(validSession({state: "authenticated"}), false);
  assert.equal(validSession("<html>gateway error</html>"), false);
  assert.equal(validSession(null), false);
  assert.equal(validSavedPortfolio(null), true);
  assert.equal(validSavedPortfolio({revision: "r", data: {basis: "value",
    as_of: "2025-02-01", positions: [{symbol: "FAMALPHA", market: "NASDAQ",
    currency: "USD", asset_type: "auto", value_krw: "100000"}]}}), true);
  assert.equal(validSavedPortfolio({revision: "r", data: {positions: "nope"}}), false);
  // A null/shapeless position row would crash the editor render.
  assert.equal(validSavedPortfolio({revision: "r", data: {basis: "value",
    as_of: "2025-02-01", positions: [null]}}), false);
  assert.equal(validSavedPortfolio({revision: "r", data: {basis: "value",
    as_of: "2025-02-01", positions: [{market: "NASDAQ"}]}}), false);
  assert.equal(validSavedPortfolio({revision: "r", data: {basis: "sideways",
    as_of: "2025-02-01", positions: []}}), false);
  assert.equal(validReportList([{id: "r", created_at: 1, as_of: "2025-02-01", position_count: 2}]), true);
  assert.equal(validReportList([{id: "r"}]), false);
  assert.equal(validJobList([{id: "j", report_id: "r", status: "queued",
    kind: "deep", reason: null}]), true);
  assert.equal(validJobList([{id: "j", report_id: "r", status: "queued", kind: "paid"}]), false);
  assert.equal(validJobList([{id: "j", report_id: "r", status: "failed",
    kind: "deep", reason: 42}]), false);
  const savedReport = {id: "r", created_at: 1,
    basic: {as_of: "2025-02-01", valuation_source: "fixture", total_krw: null,
      position_count: 1, top_weight_pct: 100, top_three_weight_pct: 100,
      concentration_hhi: 1, synthetic: true,
      scenario: {currency: "KRW", reason: "fixture", coverage_pct: null,
        horizons: [{months: 12, return_basis: "cumulative",
          rolling: {status: "unavailable"}, monte_carlo: {status: "unavailable"}}],
        price_sources: [], fx_source: null}},
    snapshot: {positions: [{symbol: "FAMALPHA", market: "NASDAQ",
      currency: "USD", value_krw: null, weight_pct: 100,
      price_source: "fixture"}]},
    summary: null, deep: null};
  assert.equal(validSavedReport(savedReport), true);
  assert.equal(validSavedReport({id: "r", basic: {}}), false);
  // Core basic/snapshot fields the panel dereferences unconditionally.
  assert.equal(validSavedReport({...savedReport,
    basic: {...savedReport.basic, concentration_hhi: undefined}}), false);
  assert.equal(validSavedReport({...savedReport,
    snapshot: {positions: [null]}}), false);
  assert.equal(validSavedReport({...savedReport,
    basic: {...savedReport.basic, scenario: {currency: "KRW"}}}), false);
  assert.equal(validSavedReport({...savedReport,
    basic: {...savedReport.basic, scenario: {...savedReport.basic.scenario,
      coverage_pct: undefined}}}), false);
  assert.equal(validSavedReport({...savedReport,
    summary: {takeaways: [{metric: "m"}]}}), false);
  assert.equal(validSavedReport({...savedReport,
    deep: {status: "partial", report: {partial_reasons: "nope"}}}), false);
  // Terms: consent needs a non-empty body and the disclaimer.
  const terms = {version: "v1", draft: true, notice: "안내",
    backup_retention_days: 7, disclaimer: "면책",
    sections: [{title: "약관", body: "본문"}]};
  assert.equal(validTerms(terms), true);
  assert.equal(validTerms({...terms, sections: []}), false);
  assert.equal(validTerms({...terms, disclaimer: ""}), false);
  assert.equal(validTerms({...terms, disclaimer: undefined}), false);
  assert.equal(validInvite({code: "x".repeat(43)}), true);
  assert.equal(validInvite({}), false);
  const cap = {cap_micro_usd: 100, used_micro_usd: 1,
    override_micro_usd: null, default_micro_usd: 100, ratio: 0.01,
    level: 0, badge: false};
  assert.equal(validAdminState({admin_id: "owner", members: [], invites: [],
    recent_members: [], global_caps: {day: cap, month: cap},
    provider: "openai", provider_configured: true,
    provider_model: "gpt-5.4-mini", ai_enabled: false,
    usage: [], queue: {}, audit: []}), true);
  // Member usage buckets / quota parts are dereferenced while sorting.
  assert.equal(validAdminState({admin_id: "owner",
    members: [{id: "m", email: "m@example.test", trusted: false,
      blocked: false, usage: {}, quota: {}}],
    invites: [], recent_members: [], global_caps: {day: cap, month: cap},
    provider: "openai", provider_configured: true,
    provider_model: null, ai_enabled: false,
    usage: [], queue: {}, audit: []}), false);
  assert.equal(validAdminState({admin_id: "owner", members: [], invites: [],
    recent_members: [], global_caps: {day: {}, month: {}},
    provider: "openai", provider_configured: "yes",
    provider_model: null, ai_enabled: false,
    usage: [], queue: {}, audit: []}), false);
  assert.equal(validAdminState({members: [], invites: [], usage: [], queue: {}, audit: []}), false);
  assert.equal(validAdminState({members: []}), false);
});

test("error boundary, retry and duplicate-submit guards are wired", () => {
  const hosted = fs.readFileSync(new URL("../src/hosted/main.tsx", import.meta.url), "utf8");
  const local = fs.readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  const admin = fs.readFileSync(new URL("../src/hosted/admin.tsx", import.meta.url), "utf8");
  const reports = fs.readFileSync(new URL("../src/hosted/reports.tsx", import.meta.url), "utf8");
  const panel = fs.readFileSync(new URL("../src/hosted/portfolio-panel.tsx", import.meta.url), "utf8");
  const client = fs.readFileSync(new URL("../src/hosted/client.ts", import.meta.url), "utf8");
  assert.match(hosted, /<ErrorBoundary label="hosted">/);
  assert.match(local, /<ErrorBoundary label="local">/);
  assert.match(hosted, /다시 불러오기/);
  assert.match(hosted, /세션 다시 확인/);
  assert.match(local, /연결 다시 시도/);
  assert.match(hosted, /busyRef\.current/);
  assert.match(admin, /busyRef\.current/);
  assert.match(reports, /duplicate-submit guard/);
  assert.match(panel, /duplicate-submit guard/);
  // Every busy guard is ref-based (state alone lets a same-tick
  // double submit through): Gate + Workspace in main, plus reports
  // and the portfolio panel.
  assert.ok((hosted.match(/busyRef\.current/g) ?? []).length >= 4,
            "Gate and Workspace busyRef guards");
  assert.match(reports, /busyRef\.current/);
  assert.match(panel, /busyRef\.current/);
  // Validators are actually passed at the call sites, not just defined.
  for (const name of ["validSession", "validSavedPortfolio", "validReportList",
                      "validJobList", "validSavedReport"]) {
    assert.match(hosted, new RegExp(name), name);
  }
  assert.match(admin, /validAdminState/);
  assert.match(admin, /validInvite/);
});

test("PR5 deep display, snapshot quality and remaining busy guards", () => {
  const reports = fs.readFileSync(new URL("../src/hosted/reports.tsx", import.meta.url), "utf8");
  // Summary, limitations, technical reason and partial reasons are
  // rendered, not just present in the payload type.
  for (const marker of ["report.summary", "report.limitations", "partial_reasons",
                        "row.reason", "price_basis", "price_quality",
                        "snapshot.warnings", "조건부 영향"]) {
    if (marker !== "조건부 영향") assert.match(reports, new RegExp(marker.replace(".", "\\.")), marker);
  }
  const evidence = fs.readFileSync(
    new URL("../src/components/report-evidence.tsx", import.meta.url), "utf8");
  // FindingText keeps the conditional-impact section instead of
  // truncating the claim at it.
  assert.match(evidence, /조건부 영향/);
  assert.doesNotMatch(evidence, /split\("\\n조건부 영향: "\)\[0\]/);
  // The three screens that still relied on busy state alone now use
  // ref guards like the rest.
  for (const path of ["../src/hosted/connections.tsx",
                      "../src/components/manual-portfolio.tsx",
                      "../src/components/research-console.tsx"]) {
    const source = fs.readFileSync(new URL(path, import.meta.url), "utf8");
    assert.match(source, /busyRef\.current/, path);
  }
});

test("stage 1 consent, export confirmation and disclaimer are wired", () => {
  const hosted = fs.readFileSync(new URL("../src/hosted/main.tsx", import.meta.url), "utf8");
  const reports = fs.readFileSync(new URL("../src/hosted/reports.tsx", import.meta.url), "utf8");
  const admin = fs.readFileSync(new URL("../src/hosted/admin.tsx", import.meta.url), "utf8");
  const terms = fs.readFileSync(new URL("../src/hosted/terms.tsx", import.meta.url), "utf8");
  assert.match(terms, /동의합니다/);
  assert.match(hosted, /consent_version/);
  // Consent echoes the fetched terms version (the server's
  // encryption-state token), never a hard-coded version.
  assert.match(hosted, /needsConsent \? terms\?\.version/);
  assert.match(hosted, /consent\(terms\.version\)/);
  assert.match(hosted, /backup_retention_days/);
  assert.match(hosted, /downloadExport\("\/account\/export"/);
  assert.match(reports, /DISCLAIMER/);
  assert.match(reports, /downloadExport/);
  assert.match(admin, /감사 로그/);
  assert.doesNotMatch(hosted + reports, /href=\{apiUrl\([^)]*export/);
});

test("data rights stay reachable without consent, even after expiry", () => {
  const hosted = fs.readFileSync(new URL("../src/hosted/main.tsx", import.meta.url), "utf8");
  // Consent screen carries export/delete/logout without agreeing.
  assert.match(hosted, /동의 없이 데이터 권리 행사/);
  assert.match(hosted, /function DataRights/);
  assert.match(hosted, /downloadExport\("\/account\/export"/);
  assert.match(hosted, /api\("\/account", "DELETE"\)/);
  // Expired session or blocked account: data-rights-only entry,
  // only for an existing account (never for a fresh invite), and a
  // blocked account gets no general login form.
  assert.match(hosted, /session\.state === "login" && session\.account_exists &&\s+\(session\.consent_required \|\| session\.blocked\)/);
  assert.match(hosted, /data_rights: true/);
  assert.match(hosted, /내보내기·삭제만 열기/);
  assert.match(hosted, /session\.state === "data_rights"/);
  assert.match(hosted, /차단된 계정의 데이터 권리/);
  assert.match(hosted, /enteredSites && !blockedLogin/);
});

test("stage 1.5 admin remote user management is wired", () => {
  const admin = fs.readFileSync(
    new URL("../src/hosted/admin.tsx", import.meta.url), "utf8");
  // User list with lineage/usage/quota, trusted protection, bulk
  // preview-then-confirm for logout and block as separate actions,
  // global caps with threshold badges, and recent signups.
  for (const marker of ["사용자 목록", "초대 계보", "지인으로 표시",
                        "지인 제외 전원 로그아웃 미리보기",
                        "지인 제외 전원 차단 미리보기",
                        "/admin/bulk/preview", "/admin/bulk",
                        "expected_target_ids", "전체 비용 상한",
                        "상한 {cap.level}% 도달", "최근 가입",
                        "계보 로그아웃", "계보 차단", "쿼터 저장",
                        "강제 로그아웃", "계정 차단", "차단 해제",
                        "reason_code"]) {
    assert.match(admin, new RegExp(marker.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")), marker);
  }
  // Period filter + usage sorting controls exist.
  for (const marker of ["오늘", "이번 달", "전체", "비용 순", "토큰 순"]) {
    assert.match(admin, new RegExp(marker), marker);
  }
});

import { authorizeUrl, parseCallback } from "../src/hosted/oidc.ts";

test("stage 4 sessions, BYOK, observability and OIDC are wired", () => {
  const read = name => fs.readFileSync(
    new URL(`../src/hosted/${name}`, import.meta.url), "utf8");
  const account = read("account.tsx");
  const admin = read("admin.tsx");
  const reports = read("reports.tsx");
  const client = read("client.ts");
  // Session self-service + write-only BYOK key handling.
  for (const marker of ["/sessions", "/sessions/revoke-others",
                        "다른 세션 모두 로그아웃", "/byok",
                        "개인 API 키 (BYOK)", "type=\"password\"",
                        "setKeyInput(\"\")"]) {
    assert.ok(account.includes(marker), marker);
  }
  assert.ok(!account.includes("localStorage"), "BYOK key in storage");
  // Admin observability/alerts and BYOK funding choice.
  for (const marker of ["관측과 알림", "/admin/alerts/dispatch",
                        "미확정(uncertain) 원장", "알림 웹훅",
                        "복호화 불가 필드", "unknown_key"]) {
    assert.ok(admin.includes(marker), marker);
  }
  assert.ok(reports.includes("내 API 키(BYOK)"));
  // BYOK-only lane, funding conflict, admin BYOK usage display.
  assert.ok(reports.includes("operator_ai_enabled"));
  assert.ok(admin.includes("byok_usage"));
  assert.ok(admin.includes("alerts_dispatched"));
  assert.ok(client.includes("funding_conflict"));
  assert.ok(client.includes("byok_key_required"));
  assert.ok(client.includes("data_unavailable"));
  // Data BYOK: FRED/OpenDART key inputs are write-only server
  // registration, never browser storage or a mock vault.
  const connections = read("connections.tsx");
  for (const marker of ["/data-keys", "FRED 거시 지표", "OpenDART 공시",
                        "개인 키 설정됨", "키 삭제",
                        "type=\"password\""]) {
    assert.ok(connections.includes(marker), marker);
  }
  assert.ok(!connections.includes("localStorage"),
            "data key in browser storage");
  assert.ok(!connections.includes("mock-fred"),
            "mock FRED vault still wired");
  assert.ok(client.includes("data_byok_unavailable"));
  assert.ok(admin.includes("data_keys_present"));
  assert.ok(admin.includes("data_key_set"));
  // OIDC PKCE authorize URL + state-checked callback parsing.
  const url = new URL(authorizeUrl(
    {issuer: "https://idp.example.test", clientId: "client-1",
     redirectUri: "https://app.example.test/callback"},
    "challenge-1", "state-1", "nonce-1"));
  assert.equal(url.pathname, "/authorize");
  const tenant = new URL(authorizeUrl(
    {issuer: "https://idp.example.test/tenant-a", clientId: "client-1",
     redirectUri: "https://app.example.test/callback"},
    "challenge-1", "state-1", "nonce-1"));
  assert.equal(tenant.pathname, "/tenant-a/authorize");
  assert.equal(url.searchParams.get("code_challenge_method"), "S256");
  assert.equal(url.searchParams.get("response_type"), "code");
  assert.deepEqual(parseCallback("?code=abc&state=state-1", "state-1"),
                   {code: "abc"});
  assert.equal(parseCallback("?code=abc&state=wrong", "state-1"), null);
  assert.equal(parseCallback("?error=access_denied&state=state-1",
                             "state-1"), null);
});

test("export round-trip warning, restore file, reason labels, draft scope", () => {
  const hosted = fs.readFileSync(new URL("../src/hosted/main.tsx", import.meta.url), "utf8");
  const panel = fs.readFileSync(new URL("../src/hosted/portfolio-panel.tsx", import.meta.url), "utf8");
  const client = fs.readFileSync(new URL("../src/hosted/client.ts", import.meta.url), "utf8");
  // Oversized full export warns and the portfolio-only restore file
  // is offered in both account settings and data rights.
  assert.match(hosted, /restorable === false/);
  assert.equal((hosted.match(/\/account\/export\/portfolio/g) ?? []).length, 2);
  assert.match(client, /x-export-restorable/);
  // Every backend job reason reads as Korean, never a raw code.
  for (const code of ["permission_revoked", "ai_stopped",
                      "membership_revoked", "session_revoked",
                      "account_deleted", "report_deleted",
                      "user_cancelled", "lease_lost",
                      "deadline_partial", "usage_unconfirmed"]) {
    assert.ok(client.includes(code + ":"), code);
  }
  // Draft scope is stated honestly: tab switches keep it, refresh
  // does not (beforeunload warning, not browser-storage recovery).
  assert.match(panel, /탭을 오가는 동안은 유지되지만, 새로고침하거나 페이지를 떠나면 사라집니다/);
  assert.doesNotMatch(hosted, /localStorage\.setItem\([^)]*draft/);
});

test("cross-review fixes: session keep, revision conflict, guards, logout", () => {
  const read = name => fs.readFileSync(
    new URL(`../src/hosted/${name}`, import.meta.url), "utf8");
  const main = read("main.tsx"), account = read("account.tsx");
  const admin = read("admin.tsx"), panel = read("portfolio-panel.tsx");
  const boundary = fs.readFileSync(
    new URL("../src/components/error-boundary.tsx", import.meta.url), "utf8");
  const console_ = fs.readFileSync(
    new URL("../src/components/research-console.tsx", import.meta.url), "utf8");
  // 1. Transient session-refresh failure keeps the last session and
  // workspace (only 401/403 transition away), with a retry banner
  // rendered above the workspace too.
  assert.match(main, /sessionRef\.current\.state === "loading"/);
  assert.match(main, /저장되지 않은 편집 내용은 그대로 유지됩니다/);
  assert.doesNotMatch(main, /else \{setSession\(\{state: "platform"\}\); setFailure/);
  // 2. Saves expect the baseline revision, and a dirty draft facing a
  // newer adopted revision shows the conflict instead of clobbering.
  assert.match(main, /expected_revision: baselineRevision/);
  assert.doesNotMatch(main, /expected_revision: data\?\.revision/);
  assert.match(main, /revisionConflict/);
  assert.match(main, /충돌로 거부됩니다/);
  // 3. Account-settings current-session logout runs the workspace
  // unsaved confirmation before revoking the session.
  assert.match(main, /confirmLogout=\{confirmLogout\}/);
  assert.match(account, /row\.current && !confirmLogout\(\)/);
  assert.ok(account.indexOf("confirmLogout()") <
            account.indexOf("/sessions/${row.id}"),
            "confirm precedes session revoke");
  // 4. Generate/invite in-flight guards live in the workspace, above
  // the tab panels that unmount on tab switch.
  assert.match(main, /const generateGuard = useRef\(false\)/);
  assert.match(main, /const inviteGuard = useRef\(false\)/);
  assert.match(main, /inviteGuard=\{inviteGuard\}/);
  assert.match(admin, /inviteGuard\.current/);
  // 5. Applying an import preview over dirty edits asks first.
  assert.match(panel, /dirty && !window\.confirm/);
  assert.match(panel, /미리보기를 적용하면 현재 편집 내용/);
  // 7. Logout API failure stays put with a retry, never navigates
  // away as if the session had ended.
  assert.match(main, /로그아웃 요청이 실패했습니다/);
  assert.match(main, /로그아웃 다시 시도/);
  assert.doesNotMatch(main, /finally \{\s+localStorage\.setItem\(SESSION_CHANGED/);
  // 9. Local report carries the one-line disclaimer.
  assert.match(console_, /투자 자문이나 특정 종목의 매수·매도 추천이 아닙니다/);
  // 10. Each hosted tab panel has its own compact boundary so a panel
  // crash cannot unmount the workspace holding the draft/invite.
  assert.equal((main.match(/<ErrorBoundary compact/g) ?? []).length, 5);
  assert.match(boundary, /compact/);
  assert.match(boundary, /초대 코드도 유지됩니다/);
});

// Report rendering structure: there is no DOM renderer in this repo,
// so the rendered report's load-bearing pieces are pinned in source —
// observation vs conditional narrative, fund exclusion from the
// company financial table, period-basis labels, evidence buttons,
// partial-reason alerts and the disclaimer.  A refactor that drops
// one of these from the render path fails here instead of silently
// shipping a report without its 근거 or 부분 완료 사유.
test("report rendering keeps observation, evidence and partial reasons", () => {
  const evidence = fs.readFileSync(
    new URL("../src/components/report-evidence.tsx", import.meta.url), "utf8");
  const console_ = fs.readFileSync(
    new URL("../src/components/research-console.tsx", import.meta.url), "utf8");
  const reports = fs.readFileSync(
    new URL("../src/hosted/reports.tsx", import.meta.url), "utf8");
  // FindingText separates the observation (collapsed) from the
  // interpretation / conditional path and keeps 조건부 영향 visible.
  for (const marker of ["\\n해석: ", "\\n조건부 해석: ", "\\n전달 경로: ",
                        "근거가 된 관측 보기", "조건부 영향"]) {
    assert.ok(evidence.includes(marker), marker);
  }
  // FinancialEvidence: funds never get a company financial table, and
  // period bases are labelled distinctly (quarter vs cumulative...).
  assert.match(evidence, /asset_type!=="fund"/);
  for (const label of ["단일분기", "누적", "연간", "기말 시점",
                       "반기 누적", "9개월 누적", "공식 재무수치",
                       "계산 지표와 입력 근거", "FCF 참고치"]) {
    assert.ok(evidence.includes(label), label);
  }
  assert.match(evidence, /onSource\(row\.evidence_id\)/);
  // Local console: findings render counterpoint/revisit/evidence, the
  // partial reasons and limitations stay visible, export keeps them.
  for (const marker of ["반대 설명", "재검토 조건", "근거 {f.evidence_ids.length}개 보기",
                        "부분 완료 원인", "세부 진단", "분석 한계 및 수집 경고",
                        "조건부 시나리오", "근거 기반 신뢰도"]) {
    assert.ok(console_.includes(marker), marker);
  }
  assert.match(console_, /<FinancialEvidence raw=\{r\.research_v2\?\.companies\}/);
  assert.match(console_, /<FindingText claim=\{f\.claim\}\/>/);
  // Hosted report: partial reasons alert, per-finding evidence ids,
  // limitations, source list and the disclaimer are all rendered.
  for (const marker of ["부분 완료 사유", "확인 사항", "근거 {finding.evidence_ids",
                        "근거 자료", "확인하지 못한 항목", "DISCLAIMER"]) {
    assert.ok(reports.includes(marker), marker);
  }
  assert.match(reports, /투자 자문이나 특정 종목의 매수·매도 추천이 아닙니다/);
  assert.match(reports, /partial\(부분 완료\)로 표시됩니다/);
});

// New backend diagnostics fields in the hosted path: the validator
// behaviour is tested directly below (real function, real shapes);
// the render wiring can only be string-pinned here because there is
// no DOM renderer in this repo -- those pins prove the helper calls
// exist in source, not that the rendered output is correct.  The
// line-building behaviour itself is covered in tests/contracts.mjs.
test("hosted collection/cross-review diagnostics validate and render", () => {
  const collection = {status: "partial", sources: 2,
    summary: {success: 1, partial: 0, failed: 1},
    entries: [
      {scope: "portfolio", symbol: "TEST", provider: "SEC",
       status: "success", reason: "자료 확보", warning: null, sources: 2},
      {scope: "macro", symbol: null, provider: "FRED",
       status: "failed", reason: "수집 실패: timeout", sources: 0}]};
  const base = {id: "r", created_at: 1,
    basic: {as_of: "2025-02-01", valuation_source: "fixture", total_krw: null,
      position_count: 1, top_weight_pct: 100, top_three_weight_pct: 100,
      concentration_hhi: 1, synthetic: true,
      scenario: {currency: "KRW", reason: "fixture", coverage_pct: null,
        horizons: [{months: 12, return_basis: "cumulative",
          rolling: {status: "unavailable"}, monte_carlo: {status: "unavailable"}}],
        price_sources: [], fx_source: null}},
    snapshot: {positions: [{symbol: "TEST", market: "NASDAQ",
      currency: "USD", value_krw: null, weight_pct: 100,
      price_source: "fixture"}]},
    summary: null};
  const deep = report => ({...base, deep: {status: "partial", report}});
  // Valid new fields (top-level and research_v2) are accepted.
  assert.equal(validSavedReport(deep({
    collection_status: collection,
    research_v2: {collection_status: collection, companies: [
      {symbol: "TEST", collection_status: collection.entries,
       cross_review_diagnostic: {status: "empty", comparison_count: 0,
         checked_links: 1, empty_reasons: ["대조 대상 없음"],
         rejected: [{link_index: 0, reason_code: "no_macro_links"}]},
       synthesis_selection_audit: [
         {side: "macro", selected: false, exclusion_reason: "예산 초과"}]}]},
  })), true);
  // Older reports without the fields still validate.
  assert.equal(validSavedReport(deep({})), true);
  // Drifted shapes are rejected instead of crashing the panel or
  // silently dropping the diagnostic.
  assert.equal(validSavedReport(deep({
    collection_status: {...collection, status: "done"}})), false);
  assert.equal(validSavedReport(deep({
    collection_status: {...collection, entries: [{provider: "SEC"}]}})),
    false);
  assert.equal(validSavedReport(deep({research_v2: {companies: [
    {symbol: "TEST", cross_review_diagnostic: {status: "matched"}}]}})),
    false);
  assert.equal(validSavedReport(deep({research_v2: {companies: [
    {symbol: "TEST", cross_review_diagnostic:
      {status: "empty", empty_reasons: "없음"}}]}})), false);
  // Render wiring pins (see limitation note above).
  const reports = fs.readFileSync(
    new URL("../src/hosted/reports.tsx", import.meta.url), "utf8");
  const console_ = fs.readFileSync(
    new URL("../src/components/research-console.tsx", import.meta.url), "utf8");
  for (const marker of ["collectionDiagnosticLines(data)",
                        "crossReviewDiagnosticLines(data)",
                        "sourceNatureLabel",
                        "provider: source.provider"]) {
    assert.ok(reports.includes(marker), marker);
  }
  for (const marker of ["collectionDiagnosticLines(report)",
                        "crossReviewDiagnosticLines(report)",
                        "sourceNatureLabel(s)", "confidence_reason"]) {
    assert.ok(console_.includes(marker), marker);
  }
});
