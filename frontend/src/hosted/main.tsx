import { StrictMode, useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { Activity, BriefcaseBusiness, ChartNoAxesCombined, FileText, LogOut, Settings, ShieldCheck } from "lucide-react";
import { Admin, type InviteDraft } from "./admin";
import { api, ApiError, describe, downloadExport, validJobList, validReportList,
  validSavedPortfolio, validSavedReport, validSession } from "./client";
import { TermsBox, useTerms } from "./terms";
import { AccountPanels } from "./account";
import { Connections } from "./connections";
import { PortfolioPanel } from "./portfolio-panel";
import { emptyPortfolio, samePortfolio, type ParsedPortfolioFile, type Portfolio, type SavedPortfolio } from "./portfolio-input";
import { activeJob, Reports, type Capability, type Job, type ReportItem, type SavedReport } from "./reports";
import { DeviceVault, SESSION_CHANGED } from "./vault";
import { ErrorBoundary } from "../components/error-boundary";
import "./style.css";

type Session = {state: "loading" | "platform" | "denied"}
  | {state: "invitation" | "login"; terms_version: string; consent_required: boolean;
     account_exists: boolean; blocked: boolean}
  | {state: "consent" | "data_rights"; terms_version: string; email: string;
     account_id: string; backup_retention_days: number}
  | (Capability & {state: "authenticated"});
type Config = {synthetic_login: boolean; sign_in: string; sign_out: string};
type Tab = "portfolio" | "reports" | "connections" | "account" | "admin";
const tabs = [
  {key: "portfolio", label: "내 포트폴리오", icon: BriefcaseBusiness},
  {key: "reports", label: "저장한 보고서", icon: FileText},
  {key: "connections", label: "데이터 연결", icon: Activity},
  {key: "account", label: "계정 설정", icon: Settings},
  {key: "admin", label: "서비스 관리", icon: ShieldCheck},
] as const;

function Brand() {
  return <div className="brand"><span className="brand-icon"><ChartNoAxesCombined size={24}/></span>
    <div><strong>Equity<span>Lens</span></strong><small>비공개 투자 리서치</small></div></div>;
}

// Data rights without consent: declining (re-)consent must not lock
// the owner out of their own data. Export, account deletion and
// logout stay available on the consent screen; the backend exempts
// exactly those routes from the consent gate.
function DataRights({accountId, backupRetentionDays, onLogout, blocked = false}: {
  accountId: string; backupRetentionDays: number;
  onLogout(afterDelete?: boolean): void; blocked?: boolean;
}) {
  const [confirm, setConfirm] = useState<"" | "export" | "delete">("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  async function run(action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError(""); setNotice("");
    try {await action();} catch (err) {setError(describe(err));}
    finally {busyRef.current = false; setBusy(false);}
  }
  return <div className="data-rights">
    <strong>{blocked ? "차단된 계정의 데이터 권리" : "동의 없이 데이터 권리 행사"}</strong>
    <p className="muted">{blocked
      ? "계정이 차단되어 일반 기능은 사용할 수 없지만, 저장한 데이터를 내보내거나 계정을 삭제하고 로그아웃할 수 있습니다."
      : "동의하지 않아도 저장한 데이터를 내보내거나 계정을 삭제하고 로그아웃할 수 있습니다."}</p>
    {error && <p role="alert" className="alert">{error}</p>}
    {notice && <p role="status" className="notice">{notice}</p>}
    <div className="actions">
      {confirm !== "export"
        ? <button type="button" className="secondary" disabled={busy}
            onClick={() => setConfirm("export")}>계정 데이터 내보내기</button>
        : <><span role="alert">포트폴리오와 보고서 전체가 파일로 내려받아집니다. 안전한 곳에 보관하세요.</span>
          <button type="button" disabled={busy} onClick={() => void run(async () => {
            const result = await downloadExport("/account/export", "equity-lens-account.json");
            setConfirm("");
            setNotice(result.restorable === false
              ? "계정 데이터를 내보냈지만 12MB를 넘어 이 파일은 그대로 다시 가져올 수 없습니다. 포트폴리오 복원 파일을 따로 내려받으세요."
              : "계정 데이터를 내보냈습니다.");
          })}>내보내기 확인</button>
          <button type="button" className="secondary" onClick={() => setConfirm("")}>취소</button></>}
      <button type="button" className="secondary" disabled={busy}
        onClick={() => void run(async () => {
          await downloadExport("/account/export/portfolio", "equity-lens-portfolio-restore.json");
          setNotice("포트폴리오 복원 파일을 내려받았습니다. 보고서 본문은 포함되지 않으며, 이 파일은 언제든 다시 가져올 수 있습니다.");
        })}>포트폴리오 복원 파일</button>
      {confirm !== "delete" && <button type="button" className="secondary" disabled={busy}
        onClick={() => setConfirm("delete")}>계정 삭제</button>}
      <button type="button" className="secondary" disabled={busy} onClick={() => onLogout()}>
        <LogOut size={17}/>로그아웃</button>
    </div>
    {confirm === "delete" && <div className="notice">
      <p>이 계정의 서버 저장물(등록한 개인 키 포함)과 현재 기기의 옛 키 보관함을 삭제합니다. 다른 기기의 보관함은 해당 기기에서 지우세요.
        라이브 데이터는 즉시 삭제되지만, 삭제 이전 백업에는 최대 {backupRetentionDays}일 동안 사본이 남을 수 있습니다.</p>
      <div className="actions">
        <button type="button" className="danger" disabled={busy} onClick={() => void run(async () => {
          await api("/account", "DELETE");
          new DeviceVault(accountId, localStorage).remove();
          onLogout(true);
        })}>계정과 저장물 삭제 확인</button>
        <button type="button" className="secondary" onClick={() => setConfirm("")}>취소</button>
      </div>
    </div>}
  </div>;
}

function Gate({session, config, authenticate, consent, onLogout}: {session: Session; config: Config;
  authenticate(code?: string, consentVersion?: string, dataRights?: boolean): Promise<void>;
  consent(version: string): Promise<void>; onLogout(afterDelete?: boolean): void}) {
  const [code, setCode] = useState("");
  const [agreed, setAgreed] = useState(false);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [error, setError] = useState("");
  const {terms, error: termsError} = useTerms();
  const enteredSites = session.state === "login" || session.state === "invitation";
  const blockedLogin = session.state === "login" && session.blocked;
  const needsConsent = session.state === "consent"
    || (enteredSites && session.consent_required && !blockedLogin);
  return <main className="gate"><section className="gate-card">
    <Brand/>
    <h1>{session.state === "invitation" ? "초대 코드 확인"
      : session.state === "consent" ? "약관 동의"
      : session.state === "data_rights" ? "데이터 권리" : "비공개 리서치 공간"}</h1>
    <p>{session.state === "denied" ? "이 계정의 접근이 철회되었습니다."
      : session.state === "invitation" ? "승인된 이메일로 받은 일회용 코드를 입력하세요."
      : session.state === "consent" ? "안내가 개정되어 다시 동의가 필요합니다."
      : session.state === "data_rights" || blockedLogin
        ? "이 계정은 차단되어 일반 기능을 사용할 수 없습니다. 데이터 내보내기·삭제만 가능합니다."
      : "초대받은 계정으로 포트폴리오와 보고서를 관리하세요."}</p>
    {error && <p role="alert" className="alert">{error}</p>}
    {enteredSites && !blockedLogin ? <form onSubmit={e => {e.preventDefault();
      // Ref guard: a same-tick double submit must not send the
      // invite code twice before the disabled state renders.
      if (busyRef.current) return;
      busyRef.current = true; setError(""); setBusy(true);
      void authenticate(session.state === "invitation" ? code.trim() : undefined,
          needsConsent ? terms?.version : undefined)
        .catch(err => setError(describe(err)))
        .finally(() => {setCode(""); busyRef.current = false; setBusy(false);});
    }}>
      {session.state === "invitation" && <label>일회용 초대 코드<input value={code} onChange={e => setCode(e.target.value)}
        type="password" autoComplete="off" required /></label>}
      {needsConsent && <TermsBox terms={terms} error={termsError} agreed={agreed} setAgreed={setAgreed}/>}
      <button disabled={busy || (needsConsent && (!agreed || !terms))} type="submit">{session.state === "invitation" ? "초대 수락" : "내 공간 열기"}</button>
    </form> : null}
    {/* Expired session + declined re-consent, or a blocked account:
        a data-rights-only session (existing account, no invite
        consumed) leads to export/delete/logout, nothing else. */}
    {session.state === "login" && session.account_exists &&
      (session.consent_required || session.blocked) &&
      <div className="data-rights">
        <strong>{session.blocked ? "차단된 계정의 데이터 권리" : "동의 없이 데이터 권리 행사"}</strong>
        <p className="muted">{session.blocked
          ? "차단 상태에서도 저장한 데이터를 내보내거나 계정을 삭제할 수 있습니다. 일반 로그인은 차단 해제가 필요합니다."
          : "세션이 만료된 상태에서도, 다시 동의하지 않고 저장한 데이터를 내보내거나 계정을 삭제할 수 있습니다."}</p>
        <div className="actions"><button type="button" className="secondary" disabled={busy}
          onClick={() => {
            if (busyRef.current) return;
            busyRef.current = true; setError(""); setBusy(true);
            void authenticate(undefined, undefined, true)
              .catch(err => setError(describe(err)))
              .finally(() => {busyRef.current = false; setBusy(false);});
          }}>내보내기·삭제만 열기</button></div>
      </div>}
    {session.state === "consent" ? <><form onSubmit={e => {e.preventDefault();
      if (busyRef.current || !terms) return;
      busyRef.current = true; setError(""); setBusy(true);
      void consent(terms.version).catch(err => setError(describe(err)))
        .finally(() => {busyRef.current = false; setBusy(false);});
    }}>
      <TermsBox terms={terms} error={termsError} agreed={agreed} setAgreed={setAgreed}/>
      <button disabled={busy || !agreed || !terms} type="submit">동의하고 계속</button>
    </form>
    <DataRights accountId={session.account_id}
      backupRetentionDays={session.backup_retention_days} onLogout={onLogout}/></>
    : session.state === "data_rights"
      ? <DataRights accountId={session.account_id} blocked
          backupRetentionDays={session.backup_retention_days} onLogout={onLogout}/>
    : session.state === "loading" ? <p role="status">세션 확인 중</p>
      : session.state === "platform" || session.state === "denied"
        ? <a className="button" href={session.state === "denied" ? config.sign_out : config.sign_in} target="_top">
          {session.state === "denied" ? "계정 전환" : "ChatGPT로 로그인"}</a>
        : null}
    {config.synthetic_login && <div className="fixtures">
      <strong>합성 검증 계정</strong>
      <div className="actions">{["owner", "alice", "bob", "visitor"].map(name => <a key={name} className="button secondary"
        href={`/_synthetic/sign-in?account=${name}`}>{name}</a>)}</div>
    </div>}
  </section></main>;
}

function Workspace({profile, refreshProfile, onLogout}: {
  profile: Capability; refreshProfile: () => Promise<void>;
  // Resolves false when the logout request failed and the user is
  // still signed in here, so callers can restore their guards.
  onLogout: (alreadyRevoked?: boolean) => Promise<boolean>;
}) {
  const [tab, setTab] = useState<Tab>("portfolio");
  const [data, setData] = useState<SavedPortfolio | null>(null);
  const [ready, setReady] = useState(false);
  const [items, setItems] = useState<ReportItem[]>([]);
  const [selected, setSelected] = useState<SavedReport | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [exportConfirm, setExportConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [loadFailed, setLoadFailed] = useState(false);
  // Draft state lives here, above the tab panels: switching tabs
  // unmounts a panel and must not lose unsaved edits, an import
  // preview, or a freshly issued invite code. `baseline` is the last
  // saved (or initial empty) portfolio the draft is compared against.
  // Scope, deliberately: the draft survives tab switches in memory
  // only. It is NOT preserved across a page refresh -- persisting an
  // unsaved portfolio (quantities/prices) to browser storage would
  // leave sensitive data on a shared device past logout, and the
  // spec requires the beforeunload warning below, not refresh
  // recovery. The dirty banner says exactly that.
  const [draft, setDraft] = useState<Portfolio | null>(null);
  const [baseline, setBaseline] = useState<Portfolio | null>(null);
  // The revision `baseline` was loaded/saved at. Saves must expect
  // THIS revision, not whatever a later reload adopted into `data`:
  // otherwise a dirty draft silently overwrites a newer saved copy
  // instead of hitting the server's portfolio_changed conflict.
  const [baselineRevision, setBaselineRevision] = useState<string | null>(null);
  // In-flight guards for actions whose panels unmount on tab switch
  // (report generation, invite issuance): a panel-local busy ref
  // resets on remount and would allow a duplicate submit, so these
  // live here, above the tabs.
  const generateGuard = useRef(false);
  const inviteGuard = useRef(false);
  const [preview, setPreview] = useState<ParsedPortfolioFile | null>(null);
  const [invite, setInvite] = useState<InviteDraft>({email: "", code: ""});
  const dirty = draft !== null && baseline !== null && !samePortfolio(draft, baseline);
  // A reload adopted a newer saved revision while edits were dirty:
  // surface the conflict instead of letting the next save clobber it.
  const revisionConflict = dirty && (data?.revision ?? null) !== baselineRevision;
  const draftVersion = useRef(0);
  const updateDraft = (next: Portfolio) => {draftVersion.current += 1; setDraft(next);};
  const leaving = useRef(false);
  const draftState = useRef({draft, baseline});
  draftState.current = {draft, baseline};

  const fail = useCallback((err: unknown) => {setError(describe(err));
    if (err instanceof ApiError && (err.status === 401 || err.code === "permission_required")) void refreshProfile();
  }, [refreshProfile]);

  const reload = useCallback(async () => {
    const [portfolio, reports, pending] = await Promise.all([
      api<SavedPortfolio | null>("/portfolio", "GET", undefined, validSavedPortfolio),
      api<ReportItem[]>("/reports", "GET", undefined, validReportList),
      api<Job[]>("/jobs", "GET", undefined, validJobList),
    ]);
    setData(portfolio); setItems(reports); setJobs(pending);
    // Adopt the saved portfolio as the draft only when there are no
    // unsaved edits to protect; a dirty draft survives reloads too.
    const current = draftState.current;
    if (current.draft === null || current.baseline === null ||
        samePortfolio(current.draft, current.baseline)) {
      const next = portfolio?.data ?? emptyPortfolio();
      setDraft(next); setBaseline(next);
      setBaselineRevision(portfolio?.revision ?? null);
    }
    // Dirty: keep draft, baseline AND baselineRevision untouched, so
    // the adopted `data` revision cannot disarm the save conflict
    // check; `revisionConflict` above tells the user what happened.
    setReady(true); setLoadFailed(false);
  }, []);

  const unsavedRisks = [
    dirty ? "저장되지 않은 포트폴리오 변경" : "",
    invite.code ? "다시 표시할 수 없는 초대 코드" : "",
  ].filter(Boolean);
  const hasUnsaved = unsavedRisks.length > 0;
  useEffect(() => {
    if (!hasUnsaved) return;
    const warn = (event: BeforeUnloadEvent) => {
      if (!leaving.current) event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [hasUnsaved]);

  // Unsaved-work confirmation shared by every logout path (sidebar,
  // account-settings current-session logout): the check must run
  // BEFORE the session is revoked, not after.
  function confirmLogout() {
    return !hasUnsaved || window.confirm(
      `${unsavedRisks.join("과 ")}이(가) 있습니다. 로그아웃하면 사라집니다. 계속할까요?`);
  }
  async function performLogout(alreadyRevoked = false) {
    leaving.current = true;
    const done = await onLogout(alreadyRevoked);
    // Logout request failed: still signed in here, so the
    // beforeunload warning for unsaved work applies again.
    if (!done) leaving.current = false;
    return done;
  }
  function requestLogout() {
    if (confirmLogout()) void performLogout();
  }

  useEffect(() => {void reload().catch(err => {setLoadFailed(true); fail(err);});}, [reload, fail]);
  const selectedId = selected?.id;
  const hasActive = jobs.some(activeJob);
  useEffect(() => {
    if (!hasActive) return;
    const handle = window.setInterval(() => {void api<Job[]>("/jobs", "GET", undefined, validJobList).then(async pending => {
      setJobs(pending);
      if (selectedId) setSelected(await api<SavedReport>(`/reports/${selectedId}`, "GET", undefined, validSavedReport));
      if (!pending.some(activeJob)) await refreshProfile();
    }).catch(fail);}, 1800);
    return () => window.clearInterval(handle);
  }, [hasActive, selectedId, refreshProfile, fail]);

  async function run(action: () => Promise<void>) {
    // Duplicate-submit guard: a second click while an action is in
    // flight is ignored instead of double-posting (job start, delete).
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true);
    setError(""); setNotice("");
    try {await action();} catch (err) {fail(err);}
    finally {busyRef.current = false; setBusy(false);}
  }
  async function save(value: Portfolio) {
    const versionAtStart = draftVersion.current;
    const saved = await api<SavedPortfolio>("/portfolio", "PUT",
      // Bound to the baseline revision (see above), never to a
      // revision a reload adopted while the draft was dirty.
      {expected_revision: baselineRevision, data: value}, validSavedPortfolio);
    setData(saved); setBaseline(saved.data); setBaselineRevision(saved.revision);
    // Adopt the stored copy as the draft unless the user kept editing
    // while the save was in flight; those edits stay dirty, not lost.
    if (draftVersion.current === versionAtStart) setDraft(saved.data);
    setNotice("포트폴리오를 저장했습니다.");
    return saved;
  }
  async function generate(revision?: string) {
    // Workspace-level guard: switching tabs remounts the portfolio
    // panel and resets its busy ref, but this one survives, so a
    // second click cannot create a duplicate report.
    if (generateGuard.current) return;
    const target = revision ?? data?.revision;
    if (!target) return;
    generateGuard.current = true;
    try {
      const report = await api<SavedReport>("/reports", "POST", {revision: target}, validSavedReport);
      await reload(); setSelected(report); setTab("reports");
    } finally {generateGuard.current = false;}
  }
  async function removePortfolio() {
    if (data) await api(`/portfolio/${data.revision}`, "DELETE");
    const empty = emptyPortfolio();
    setData(null); setDraft(empty); setBaseline(empty); setBaselineRevision(null); setPreview(null);
  }
  function select(id: string) {
    if (!id) {setSelected(null); return;}
    void run(async () => setSelected(await api<SavedReport>(`/reports/${id}`, "GET", undefined, validSavedReport)));
  }
  function start(kind: Job["kind"], funding: "operator" | "byok" = "operator") {
    if (!selected) return;
    void run(async () => {
      await api<Job>("/jobs", "POST", {kind, report_id: selected.id,
        intent: crypto.randomUUID(), funding});
      setJobs(await api<Job[]>("/jobs", "GET", undefined, validJobList));
    });
  }

  return <div className="workspace">
    <aside className="sidebar">
      <Brand/>
      <nav aria-label="주 메뉴">{tabs.filter(item => item.key !== "admin" || profile.role === "admin").map(({key, label, icon: Icon}) =>
        <button key={key} className={key === tab ? "selected" : ""} aria-current={key === tab ? "page" : undefined}
          onClick={() => {setTab(key); if (key === "reports") setSelected(null); setNotice(""); setError("");}}>
          <Icon size={17}/>{label}
          {key === "portfolio" && dirty && <span className="dirty-dot" role="img" aria-label="저장되지 않은 변경 있음">●</span>}
          {key === "admin" && invite.code && <span className="dirty-dot" role="img" aria-label="표시 중인 초대 코드 있음">●</span>}
        </button>)}
      </nav>
      <div className="sidebar-footer"><small>{profile.email}</small><button type="button" onClick={requestLogout}><LogOut size={17}/>로그아웃</button></div>
    </aside>
    <div className="main-column">
      <header className="bar"><span>Equity Lens <span className="bar-divider">/</span> {tabs.find(item => item.key === tab)?.label}</span>
        <span className="pill"><ShieldCheck size={15}/>{profile.synthetic ? "합성 검증 환경" : "초대 전용"}</span></header>
      <main className="content">
        {error && <p role="alert" className="alert">{error}</p>}{notice && <p role="status" className="notice">{notice}</p>}
        {revisionConflict && <p role="alert" className="alert">다른 곳에서 저장한 포트폴리오가 먼저 변경됐습니다.
          지금 편집 내용은 그대로이지만, 이 상태로 저장하면 충돌로 거부됩니다.
          편집 내용을 따로 복사해 둔 뒤 새로고침해 최신 저장본을 확인하세요.</p>}
        {!ready && loadFailed && <section className="card" role="alert">
          <h2>저장 내역을 불러오지 못했습니다</h2>
          <p>연결을 확인한 뒤 다시 시도하세요. 저장된 데이터는 그대로입니다.</p>
          <button type="button" disabled={busy} onClick={() => void run(reload)}>다시 불러오기</button>
        </section>}
        {!ready && !loadFailed && tab === "portfolio" && <p role="status">저장 내역 확인 중</p>}
        {/* Per-tab boundaries: a panel crash must not unmount the
            workspace, so the draft, preview and invite code held
            above the tabs (and the sidebar itself) survive it. */}
        {ready && tab === "portfolio" && draft && <ErrorBoundary compact label="portfolio">
          <PortfolioPanel saved={data} draft={draft}
          setDraft={updateDraft} dirty={dirty} preview={preview} setPreview={setPreview}
          save={save} generate={generate} remove={removePortfolio}/></ErrorBoundary>}
        {tab === "reports" && <ErrorBoundary compact label="reports">
          <Reports key={selected?.id ?? "list"} profile={profile} items={items} selected={selected} jobs={jobs}
          select={select} start={start} cancel={id => void run(async () => {await api(`/jobs/${id}`, "DELETE"); setJobs(await api<Job[]>("/jobs", "GET", undefined, validJobList));})}
          remove={() => void run(async () => {if (selected) await api(`/reports/${selected.id}`, "DELETE"); await reload(); setSelected(null);})} /></ErrorBoundary>}
        {tab === "connections" && <ErrorBoundary compact label="connections">
          <Connections key={profile.account_id}/></ErrorBoundary>}
        {tab === "admin" && profile.role === "admin" && <ErrorBoundary compact label="admin">
          <Admin refreshProfile={refreshProfile}
          invite={invite} setInvite={setInvite} inviteGuard={inviteGuard}/></ErrorBoundary>}
        {tab === "account" && <ErrorBoundary compact label="account"><>
          <div className="heading"><div><h1>계정 설정</h1><p>{profile.email}</p></div></div>
          <section className="card"><h2>내 데이터</h2><p>저장한 포트폴리오, 보고서와 작업 상태를 내보낼 수 있습니다.</p>
            {dirty && <p role="alert" className="alert">저장되지 않은 포트폴리오 변경은 내보내기 파일에 포함되지 않습니다. 먼저 저장하세요.</p>}
            <div className="actions">{!exportConfirm
              ? <button className="secondary" onClick={() => setExportConfirm(true)}>계정 데이터 내보내기</button>
              : <><span role="alert">포트폴리오와 보고서 전체가 파일로 내려받아집니다. 안전한 곳에 보관하세요.</span>
                <button disabled={busy} onClick={() => void run(async () => {
                  const result = await downloadExport("/account/export", "equity-lens-account.json");
                  setExportConfirm(false);
                  setNotice(result.restorable === false
                    ? "계정 데이터를 내보냈지만 12MB를 넘어 이 파일은 그대로 다시 가져올 수 없습니다. 포트폴리오 복원 파일을 따로 내려받으세요."
                    : "계정 데이터를 내보냈습니다.");
                })}>내보내기 확인</button>
                <button className="secondary" onClick={() => setExportConfirm(false)}>취소</button></>}
              <button className="secondary" disabled={busy} onClick={() => void run(async () => {
                await downloadExport("/account/export/portfolio", "equity-lens-portfolio-restore.json");
                setNotice("포트폴리오 복원 파일을 내려받았습니다. 보고서 본문은 포함되지 않으며, 이 파일은 언제든 다시 가져올 수 있습니다.");
              })}>포트폴리오 복원 파일</button>
              {!confirm && <button className="secondary" onClick={() => setConfirm(true)}>계정 삭제</button>}</div>
            {confirm && <div className="notice"><p>이 계정의 서버 저장물(등록한 개인 키 포함)과 현재 기기의 옛 키 보관함을 삭제합니다. 다른 기기의 보관함은 해당 기기에서 지우세요.
              라이브 데이터는 즉시 삭제되지만, 삭제 이전 백업에는 최대 {profile.backup_retention_days}일 동안 사본이 남을 수 있습니다.</p>
              {hasUnsaved && <p role="alert" className="alert">{unsavedRisks.join("과 ")}도 함께 사라집니다.</p>}
              <div className="actions"><button className="danger" disabled={busy} onClick={() => void run(async () => {
                await api("/account", "DELETE");
                new DeviceVault(profile.account_id, localStorage).remove();
                await performLogout(true);  // account (and session) already deleted
              })}>계정과 저장물 삭제 확인</button><button className="secondary" onClick={() => setConfirm(false)}>취소</button></div>
            </div>}
          </section>
          <AccountPanels byokEnabled={profile.byok_enabled}
            encryptionEnabled={profile.encryption_enabled}
            confirmLogout={confirmLogout}
            onLogout={() => performLogout(true)}/>
        </></ErrorBoundary>}
      </main>
    </div>
  </div>;
}

function App() {
  const [session, setSession] = useState<Session>({state: "loading"});
  const [config, setConfig] = useState<Config>({synthetic_login: false, sign_in: "/signin-with-chatgpt", sign_out: "/signout-with-chatgpt"});
  const [failure, setFailure] = useState("");
  const [logoutFailed, setLogoutFailed] = useState(false);
  const sessionRef = useRef(session);
  sessionRef.current = session;
  const refresh = useCallback(async () => {
    try {
      setSession(await api<Session>("/session", "GET", undefined, validSession));
      setFailure(""); setLogoutFailed(false);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        setSession({state: "platform"}); setFailure(""); setLogoutFailed(false);
      } else if (error instanceof ApiError && error.status === 403) {
        setSession({state: "denied"}); setFailure(""); setLogoutFailed(false);
      }
      else if (sessionRef.current.state === "loading") {
        // Nothing established yet: fall back to the sign-in gate.
        setSession({state: "platform"}); setFailure(describe(error));
      } else {
        // Transient failure (network/5xx/invalid response): keep the
        // last known session and workspace mounted -- unsaved drafts
        // and invite codes must not die on a blip -- and offer retry.
        // The next successful refresh clears this banner.
        setFailure(`세션 확인에 실패했습니다. ${describe(error)} 화면과 저장되지 않은 편집 내용은 그대로 유지됩니다.`);
      }
    }
  }, []);
  useEffect(() => {
    void fetch("/app-config", {cache: "no-store"}).then(res => res.json()).then(value => {
      if (value && typeof value === "object" && typeof value.sign_in === "string" &&
          typeof value.sign_out === "string") setConfig(value as Config);
    }).catch(() => {});
    void refresh();
    const timer = setInterval(() => {if (!document.hidden) void refresh();}, 25000);
    const visibility = () => {if (!document.hidden) void refresh();};
    document.addEventListener("visibilitychange", visibility);
    const sessionChange = (event: StorageEvent) => {if (event.key === SESSION_CHANGED) void refresh();};
    window.addEventListener("storage", sessionChange);
    return () => {clearInterval(timer); document.removeEventListener("visibilitychange", visibility); window.removeEventListener("storage", sessionChange);};
  }, [refresh]);
  // alreadyRevoked: the caller already ended this session (account
  // deletion, current-session revoke), so only the navigation and
  // cross-tab broadcast remain; re-DELETEing a dead session would
  // surface as a spurious logout failure.
  async function logout(alreadyRevoked = false): Promise<boolean> {
    try {if (!alreadyRevoked) await api("/session", "DELETE");}
    catch (error) {
      // Do not navigate away pretending the session ended: it may
      // still be live server-side. Stay, say so, and offer retry.
      setLogoutFailed(true);
      setFailure(`로그아웃 요청이 실패했습니다. ${describe(error)} 아직 로그인 상태일 수 있으니 다시 시도하세요.`);
      return false;
    }
    setFailure(""); setLogoutFailed(false);
    localStorage.setItem(SESSION_CHANGED, crypto.randomUUID());
    setSession({state: "platform"});
    location.assign(config.sign_out);
    return true;
  }
  const banner = failure && <div role="alert" className="alert global-alert"><p>{failure}</p>
    <div className="actions">
      {logoutFailed && <button type="button" onClick={() => void logout()}>로그아웃 다시 시도</button>}
      <button type="button" onClick={() => void refresh()}>세션 다시 확인</button>
    </div></div>;
  return session.state === "authenticated" ?
    <>{banner}
      <Workspace key={session.account_id} profile={session} refreshProfile={refresh} onLogout={logout}/></> :
    <>{banner}
      <Gate session={session} config={config} onLogout={afterDelete => {void logout(afterDelete);}}
        authenticate={async (code, consentVersion, dataRights) => {
        await api("/session", "POST", {...(code ? {code} : {}),
          ...(consentVersion ? {consent_version: consentVersion} : {}),
          ...(dataRights ? {data_rights: true} : {})});
        await refresh();
      }} consent={async version => {
        await api("/consent", "POST", {version}); await refresh();
      }}/></>;
}

createRoot(document.getElementById("root")!).render(
  <StrictMode><ErrorBoundary label="hosted"><App/></ErrorBoundary></StrictMode>);
