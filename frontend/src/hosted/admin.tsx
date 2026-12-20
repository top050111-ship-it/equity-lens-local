import { useEffect, useRef, useState } from "react";
import { api, describe, timestamp, validAdminState, validInvite } from "./client";

type UsageBucket = {reports: number; jobs: number; tokens: number;
  spent_micro_usd: number; held_micro_usd: number; total_micro_usd: number};
type Quota = {
  effective: {day_jobs: number; month_jobs: number; day_tokens: number | null;
    month_tokens: number | null; day_micro_usd: number; month_micro_usd: number};
  overrides: Record<string, number | null>;
  remaining: {day_jobs: number; month_jobs: number; day_tokens: number | null;
    month_tokens: number | null; day_micro_usd: number; month_micro_usd: number};
  ratio: {day_cost: number | null; month_cost: number | null; month_jobs: number | null};
};
type Member = {id: string; email: string; role: string; active: boolean;
  blocked: boolean; trusted: boolean; deep_allowed: boolean;
  created_at: number | null; last_login_at: number | null;
  invite: {id: string; issued_by_email: string | null; issued_at: number | null;
    accepted_at: number | null; revoked: boolean} | null;
  usage: {today: UsageBucket; month: UsageBucket; total: UsageBucket};
  byok_present?: boolean;
  data_keys_present?: {fred: boolean; dart: boolean};
  byok_usage?: {jobs: number; tokens: number; spent_micro_usd: number;
    held_micro_usd: number};
  quota: Quota};
type Invitation = {id: string; email: string; expires_at: number; revoked: boolean;
  accepted_by: string | null; accepted_email: string | null;
  accepted_at: number | null; issued_by_email: string | null;
  issued_at: number | null};
type Cap = {cap_micro_usd: number; used_micro_usd: number;
  override_micro_usd: number | null; default_micro_usd: number;
  ratio: number | null; level: number; badge: boolean};
type AuditRow = {created_at: number; actor_id: string | null; target_id: string | null;
  event: string; detail: string | null};
type AdminState = {
  admin_id: string; members: Member[]; invites: Invitation[];
  recent_members: {id: string; email: string; role: string;
    created_at: number; trusted: boolean; blocked: boolean}[];
  global_caps: {day: Cap; month: Cap};
  provider: string; provider_configured: boolean;
  byok_configured?: boolean; ai_configured?: boolean;
  provider_model: string | null; ai_enabled: boolean;
  deep_provider_enabled?: boolean;
  data_sources?: {sec: boolean; dart: boolean; dart_daily_limit: number;
    fred?: boolean; data_byok?: boolean;
    price: boolean; price_providers: string[]};
  usage: {kind: string; funding?: string; jobs: number;
    spent_micro_usd: number; held_micro_usd: number}[];
  observability?: {
    worker: {last_seen_at: number | null; age_seconds: number | null;
      stale: boolean};
    queue_depth: number; oldest_queued_age_seconds: number | null;
    jobs_24h: {finished: number; failures: number;
      partial?: number; cancelled?: number;
      failure_rate: number | null; degraded_rate?: number | null};
    uncertain: {count: number; held_micro_usd: number;
      by_funding?: Record<string, {count: number;
        held_micro_usd: number}>};
    encryption: {configured: boolean; active_key: string | null;
      inventory: {plaintext: number; encrypted: Record<string, number>;
        unknown_key?: number; invalid?: number}};
    byok_enabled: boolean; oidc_enabled: boolean;
    alert_webhook_configured: boolean;
    alerts: {event: string; level: string; threshold?: number}[];
  };
  queue: Record<string, number>; audit: AuditRow[];
};
type BulkPreview = {action: string; count: number;
  targets: {id: string; email: string}[]};
const auditLabel: Record<string, string> = {
  invite_issued: "초대 발급", invite_revoked: "초대 철회", member_revoked: "멤버 철회",
  ai_switch: "AI 스위치", account_deleted: "계정 삭제", account_export: "계정 내보내기",
  report_export: "보고서 내보내기", consent_recorded: "약관 동의",
  member_trusted: "지인 표시 변경", member_force_logout: "강제 로그아웃",
  member_blocked: "계정 차단", member_unblocked: "차단 해제",
  member_quota_changed: "계정 쿼터 변경", global_cap_changed: "전체 비용 상한 변경",
  member_deep_changed: "심층 권한 변경", bulk_action: "일괄 조치",
  session_revoked: "세션 종료(본인)", sessions_revoked_others: "다른 세션 로그아웃",
  byok_key_set: "개인 API 키 등록", byok_key_deleted: "개인 API 키 삭제",
  data_key_set: "데이터 키 등록", data_key_deleted: "데이터 키 삭제",
  alerts_dispatched: "알림 수동 전송",
};
const reasonOptions: [string, string][] = [
  ["unspecified", "사유 미지정"], ["suspected_sharing", "초대 코드 공유 의심"],
  ["cost_control", "비용 통제"], ["security", "보안"], ["policy_violation", "정책 위반"],
  ["owner_request", "소유자 요청"],
];
const usd = (micro: number) => "$" + (micro / 1_000_000).toFixed(4);
const pct = (ratio: number | null) =>
  ratio === null ? "—" : Math.round(ratio * 100) + "%";
const when = (value: number | null) => value === null ? "기록 없음" : timestamp(value);

export type InviteDraft = {email: string; code: string};

// The invite draft (including a freshly issued one-time code, which the
// server cannot show again) lives in the workspace so switching tabs
// does not lose it; the workspace also guards logout/page close.
export function Admin({refreshProfile, invite, setInvite, inviteGuard}: {
  refreshProfile: () => Promise<void>;
  invite: InviteDraft;
  setInvite(invite: InviteDraft): void;
  // Workspace-owned in-flight guard for invite issuance: this panel
  // unmounts on tab switch, which would reset a local busy ref and
  // let a second submit issue a duplicate one-time code.
  inviteGuard: {current: boolean};
}) {
  const [state, setState] = useState<AdminState>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [reason, setReason] = useState("unspecified");
  const [period, setPeriod] = useState<"today" | "month" | "total">("month");
  const [sort, setSort] = useState("cost");
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [preview, setPreview] = useState<BulkPreview>();
  const [capDay, setCapDay] = useState("");
  const [capMonth, setCapMonth] = useState("");
  const {email, code} = invite;
  async function load() {
    const loaded = await api<AdminState>("/admin", "GET", undefined, validAdminState);
    setState(loaded);
    setCapDay(loaded.global_caps.day.override_micro_usd === null ? ""
      : String(loaded.global_caps.day.override_micro_usd / 1_000_000));
    setCapMonth(loaded.global_caps.month.override_micro_usd === null ? ""
      : String(loaded.global_caps.month.override_micro_usd / 1_000_000));
  }
  useEffect(() => {load().catch(err => setError(describe(err)));}, []);
  async function run(action: () => Promise<unknown>) {
    if (busyRef.current) return;  // duplicate-submit guard
    busyRef.current = true; setBusy(true);
    setError("");
    try { await action(); await Promise.all([load(), refreshProfile()]); }
    catch (err) { setError(describe(err)); }
    finally { busyRef.current = false; setBusy(false); }
  }
  const memberAction = (member: Member, path: string, body?: unknown,
                        method = "POST") =>
    run(() => api(`/admin/members/${member.id}/${path}`, method,
                  {reason_code: reason, ...(body as object ?? {})}));
  const members = (state?.members ?? [])
    .filter(member => filter === "all"
      || (filter === "trusted" && member.trusted)
      || (filter === "blocked" && member.blocked)
      || (filter === "active" && member.active && !member.blocked))
    .filter(member => member.email.includes(search.trim().toLowerCase()))
    .sort((a, b) => sort === "email" ? a.email.localeCompare(b.email)
      : sort === "created" ? (b.created_at ?? 0) - (a.created_at ?? 0)
      : sort === "reports" ? b.usage[period].reports - a.usage[period].reports
      : sort === "tokens" ? b.usage[period].tokens - a.usage[period].tokens
      : b.usage[period].total_micro_usd - a.usage[period].total_micro_usd);
  const emailOf = (id: string | null) => id === null ? "—"
    : state?.members.find(member => member.id === id)?.email
      ?? state?.invites.find(inv => inv.id === id)?.email ?? id.slice(0, 8);
  const capBadge = (label: string, cap: Cap) => (
    <p>{label}: {usd(cap.used_micro_usd)} / {usd(cap.cap_micro_usd)}
      {" "}({pct(cap.ratio)}){cap.badge && <span className="tag">
        상한 {cap.level}% 도달</span>}</p>);
  return <>
    <div className="heading"><div><h1>서비스 관리</h1>
      <p>사용자·초대 계보·사용량·쿼터를 원격으로 관리합니다. 토큰 비용은 소유자가 부담합니다.</p></div></div>
    {error && <p role="alert" className="alert">{error}</p>}
    {notice && <p role="status" className="notice">{notice}</p>}

    {state && <section className="card">
      <div className="card-title"><h2>전체 비용 상한</h2>
        {(state.global_caps.day.badge || state.global_caps.month.badge) &&
          <span className="tag">비용 상한 도달 경고</span>}</div>
      {capBadge("오늘", state.global_caps.day)}
      {capBadge("이번 달", state.global_caps.month)}
      <p>상한에 도달하면 신규 AI 작업이 자동으로 중지됩니다. 빈칸은 기본값
        (일 {usd(state.global_caps.day.default_micro_usd)} ·
        월 {usd(state.global_caps.month.default_micro_usd)}), 0은 즉시 중지입니다.</p>
      <form className="inline-form" onSubmit={e => {e.preventDefault(); void run(() =>
        api("/admin/global-caps", "PUT", {
          day_micro_usd: capDay.trim() === "" ? null
            : Math.round(Number(capDay) * 1_000_000),
          month_micro_usd: capMonth.trim() === "" ? null
            : Math.round(Number(capMonth) * 1_000_000),
          reason_code: reason}));}}>
        <label>일일 상한 (USD)<input type="number" min="0" step="0.01"
          value={capDay} onChange={e => setCapDay(e.target.value)} /></label>
        <label>월간 상한 (USD)<input type="number" min="0" step="0.01"
          value={capMonth} onChange={e => setCapMonth(e.target.value)} /></label>
        <button type="submit" disabled={busy}>상한 저장</button>
      </form>
    </section>}

    {state && <section className="card"><h2>최근 가입</h2>
      {!state.recent_members.length && <p>가입 기록이 없습니다.</p>}
      <ul className="report-list">{state.recent_members.map(member => (
        <li key={member.id}><div><strong>{member.email}</strong>
          <small>{timestamp(member.created_at)}
            {member.role === "admin" ? " · 소유자" : ""}
            {member.trusted ? " · 지인" : ""}{member.blocked ? " · 차단됨" : ""}</small>
        </div></li>))}</ul>
    </section>}

    <section className="card"><h2>일괄 조치 (지인·소유자 제외)</h2>
      <p>미리보기로 대상을 확인한 뒤 실행합니다. 실행 시점에 서버가 보호 목록을
        다시 계산하므로, 미리보기 후 지인으로 표시한 계정은 제외됩니다.</p>
      <div className="actions">
        <label>조치 사유<select value={reason}
          onChange={e => setReason(e.target.value)}>
          {reasonOptions.map(([value, label]) =>
            <option key={value} value={value}>{label}</option>)}</select></label>
        <button className="secondary" disabled={busy} onClick={() => void run(async () =>
          setPreview(await api<BulkPreview>("/admin/bulk/preview", "POST",
            {action: "force_logout"})))}>
          지인 제외 전원 로그아웃 미리보기</button>
        <button className="secondary" disabled={busy} onClick={() => void run(async () =>
          setPreview(await api<BulkPreview>("/admin/bulk/preview", "POST",
            {action: "block"})))}>
          지인 제외 전원 차단 미리보기</button>
      </div>
      {preview && <div className="notice">
        <p>{preview.action === "block" ? "차단" : "강제 로그아웃"} 대상
          {" "}{preview.count}명{preview.targets.length
            ? ": " + preview.targets.map(target => target.email).join(", ") : ""}</p>
        <div className="actions">
          <button disabled={busy || preview.count === 0} onClick={() => {
            if (!window.confirm(`대상 ${preview.count}명에게 실행할까요?`)) return;
            void run(async () => {
              const result = await api<BulkPreview>("/admin/bulk", "POST", {
                action: preview.action, confirm: true, reason_code: reason,
                expected_target_ids: preview.targets.map(target => target.id)});
              setNotice(`일괄 조치 완료: ${result.count}명`);
              setPreview(undefined);
            });
          }}>확인하고 실행</button>
          <button className="secondary" disabled={busy}
            onClick={() => setPreview(undefined)}>취소</button>
        </div>
      </div>}
    </section>

    <section className="card"><h2>사용자 목록</h2>
      <div className="inline-form">
        <label>기간<select value={period}
          onChange={e => setPeriod(e.target.value as typeof period)}>
          <option value="today">오늘</option><option value="month">이번 달</option>
          <option value="total">전체</option></select></label>
        <label>정렬<select value={sort} onChange={e => setSort(e.target.value)}>
          <option value="cost">비용 순</option><option value="tokens">토큰 순</option>
          <option value="reports">리포트 순</option>
          <option value="created">가입 순</option><option value="email">이메일 순</option>
        </select></label>
        <label>필터<select value={filter} onChange={e => setFilter(e.target.value)}>
          <option value="all">전체</option><option value="trusted">지인만</option>
          <option value="blocked">차단됨</option><option value="active">활성</option>
        </select></label>
        <label>이메일 검색<input type="search" value={search}
          onChange={e => setSearch(e.target.value)} /></label>
      </div>
      {!members.length && <p>표시할 사용자가 없습니다.</p>}
      <ul className="report-list">{members.map(member => (
        <MemberRow key={member.id + JSON.stringify(member.quota.overrides)}
          member={member} period={period} busy={busy}
          isOwner={member.id === state?.admin_id}
          onAction={memberAction} run={run} reason={reason} />))}</ul>
    </section>

    <section className="card">
      <h2>앱 초대 코드</h2>
      <p>24시간 동안 한 번 사용할 수 있는 이메일 전용 코드입니다. Sites 보기 권한은 Site 설정에서 관리합니다.
        코드 철회는 코드만 무효화하고, 이미 가입한 계정은 계보 조치로 따로 처리합니다.</p>
      <form className="inline-form" onSubmit={e => {e.preventDefault(); void run(async () => {
        if (inviteGuard.current) return;
        inviteGuard.current = true;
        try {
          const issued = await api<{code: string}>("/admin/invites", "POST", {email}, validInvite);
          setInvite({email: "", code: issued.code});
        } finally {inviteGuard.current = false;}
      });}}>
        <label>초대 이메일<input type="email" value={email} onChange={e => setInvite({...invite, email: e.target.value})} required /></label>
        <button type="submit" disabled={busy}>일회용 코드 만들기</button>
      </form>
      {code && <div className="notice"><label>초대 코드<input readOnly value={code} onFocus={e => e.currentTarget.select()}/></label>
        <p role="alert" className="alert">이 코드는 다시 표시할 수 없습니다. 탭을 이동해도 이 화면에 남아 있지만
          로그아웃하거나 페이지를 닫으면 사라지니, 지금 복사해 전달하세요.</p>
        <button className="secondary" onClick={() => setInvite({...invite, code: ""})}>코드 닫기</button></div>}
      {!!state?.invites.length && <ul className="report-list">{state.invites.map(inv => <li key={inv.id}>
        <div><strong>{inv.email}</strong>
          <small>{inv.revoked ? "철회됨" : inv.accepted_by ? "사용됨" : timestamp(inv.expires_at) + " 만료"}
            {" · 발급 "}{inv.issued_by_email ?? "기록 없음"}
            {inv.issued_at ? " · " + timestamp(inv.issued_at) : ""}
            {inv.accepted_by ? ` · 수락 ${inv.accepted_email ?? ""}` : ""}
            {inv.accepted_at ? " · " + timestamp(inv.accepted_at) : ""}</small></div>
        <div className="actions">
          {!inv.revoked && !inv.accepted_by &&
            <button className="secondary" disabled={busy} onClick={() => void run(() =>
              api(`/admin/invites/${inv.id}/revoke`, "POST", {reason_code: reason}))}>
              초대 철회</button>}
          {inv.accepted_by && <>
            <button className="secondary" disabled={busy} onClick={() => {
              if (window.confirm("이 초대로 가입한 계정을 강제 로그아웃할까요?"))
                void run(() => api(`/admin/invites/${inv.id}/lineage-action`, "POST",
                  {action: "force_logout", confirm: true, reason_code: reason}));
            }}>계보 로그아웃</button>
            <button className="secondary" disabled={busy} onClick={() => {
              if (window.confirm("이 초대로 가입한 계정을 차단할까요?"))
                void run(() => api(`/admin/invites/${inv.id}/lineage-action`, "POST",
                  {action: "block", confirm: true, reason_code: reason}));
            }}>계보 차단</button>
          </>}
        </div>
      </li>)}</ul>}
    </section>

    {state && <section className="card">
      <div className="card-title"><h2>서비스 상태와 월 사용량</h2><span className="tag">{state.ai_enabled ? "AI 켜짐" : "AI 꺼짐"}</span></div>
      <p>대기 {state.queue.queued ?? 0}건 · 실행 {state.queue.running ?? 0}건</p>
      <p>제공자 {state.provider === "openai"
          ? `실모델 (${state.provider_model ?? "모델 미설정"}) · 심층 ${state.deep_provider_enabled ? "열림(계정별 권한 필요)" : "닫힘"}`
          : state.provider === "mock" ? "모의 (합성 검증 전용)" : "없음 (비활성)"}
        {state.provider !== "disabled" && !state.provider_configured
          ? state.byok_configured
            ? " · 운영자 키 없음 (BYOK 본인 부담만 열림)"
            : " · 설정 미완료라 켤 수 없음" : ""}</p>
      {state.data_sources && <p>실데이터 출처 SEC {state.data_sources.sec ? "켜짐" : "꺼짐"}
        {" · "}DART {state.data_sources.dart
          ? `켜짐(일일 상한 ${state.data_sources.dart_daily_limit}건)` : "꺼짐"}
        {" · "}FRED {state.data_sources.fred ? "켜짐" : "꺼짐"}
        {" · "}개인 데이터 키 {state.data_sources.data_byok ? "켜짐" : "꺼짐"}
        {" · "}시세 {state.data_sources.price
          ? `켜짐(${state.data_sources.price_providers.join(", ")})` : "꺼짐"}</p>}
      <ul className="sources">{state.usage.map(row => <li key={row.kind + (row.funding ?? "")}>{row.kind === "summary" ? "요약" : "심층"}{row.funding === "byok" ? " · BYOK(본인 부담)" : ""} {row.jobs}건
        · 정산 {usd(row.spent_micro_usd)} · 예약 {usd(row.held_micro_usd)}</li>)}</ul>
      <button disabled={busy || !(state.ai_configured ?? state.provider_configured)} onClick={() => void run(() => api("/admin/ai", "PUT", {enabled: !state.ai_enabled}))}>
        {state.ai_enabled ? "AI 중지" : state.provider === "openai" ? "실모델 AI 시작" : "모의 AI 시작"}</button>
    </section>}

    {state?.observability && <section className="card">
      <div className="card-title"><h2>관측과 알림</h2>
        <span className="tag">{state.observability.alerts.length
          ? `알림 ${state.observability.alerts.length}건` : "알림 없음"}</span></div>
      <p>워커 {state.observability.worker.last_seen_at === null
          ? "아직 실행 기록 없음"
          : `${state.observability.worker.age_seconds}초 전 확인${state.observability.worker.stale ? " · 응답 없음(오래됨)" : ""}`}
        {" · "}대기열 {state.observability.queue_depth}건
        {state.observability.oldest_queued_age_seconds !== null
          ? ` · 가장 오래된 대기 ${state.observability.oldest_queued_age_seconds}초` : ""}</p>
      <p>최근 24시간 종료 작업 {state.observability.jobs_24h.finished}건
        · 실패 {state.observability.jobs_24h.failures}건
        · 부분 완료 {state.observability.jobs_24h.partial ?? 0}건
        · 취소 {state.observability.jobs_24h.cancelled ?? 0}건(실패율 제외)
        {state.observability.jobs_24h.failure_rate !== null
          ? ` (실패율 ${Math.round(state.observability.jobs_24h.failure_rate * 100)}%)` : ""}
        {" · "}미확정(uncertain) 원장 운영자 {state.observability.uncertain.by_funding?.operator?.count ?? state.observability.uncertain.count}건
        · BYOK {state.observability.uncertain.by_funding?.byok?.count ?? 0}건
        · 예약 {usd(state.observability.uncertain.held_micro_usd)}</p>
      <p>저장 암호화 {state.observability.encryption.configured
          ? `켜짐 (활성 키 ${state.observability.encryption.active_key ?? "?"})`
          : "꺼짐 (평문)"}
        {" · "}평문 필드 {state.observability.encryption.inventory.plaintext}개
        {((state.observability.encryption.inventory.invalid ?? 0)
          + (state.observability.encryption.inventory.unknown_key ?? 0)) > 0
          && <>{" · "}복호화 불가 필드 {(state.observability.encryption.inventory.invalid ?? 0)
            + (state.observability.encryption.inventory.unknown_key ?? 0)}개
            (미지 키 {state.observability.encryption.inventory.unknown_key ?? 0}
            · 형식 오류 {state.observability.encryption.inventory.invalid ?? 0})</>}
        {" · "}BYOK {state.observability.byok_enabled ? "켜짐" : "꺼짐"}
        {" · "}OIDC {state.observability.oidc_enabled ? "켜짐" : "꺼짐"}
        {" · "}알림 웹훅 {state.observability.alert_webhook_configured
          ? "설정됨" : "꺼짐 (외부 전송 없음)"}</p>
      {state.observability.alerts.length > 0 && <ul className="sources">
        {state.observability.alerts.map((alert, index) => <li key={index}>
          {alert.level === "error" ? "긴급" : "주의"} · {alert.event}
          {alert.threshold ? ` · ${alert.threshold}% 도달` : ""}</li>)}
      </ul>}
      <div className="actions">
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void run(async () => {
            const result = await api<{sent: number; suppressed: number;
              failed: number; webhook_configured: boolean}>(
              "/admin/alerts/dispatch", "POST", {});
            setNotice(result.webhook_configured
              ? `알림 전송 ${result.sent}건 · 억제 ${result.suppressed}건 · 실패 ${result.failed}건`
              : "웹훅이 설정되지 않아 외부로 전송하지 않았습니다.");
          })}>현재 알림 전송</button>
      </div>
    </section>}

    {state && <section className="card"><h2>감사 로그</h2>
      <p>최근 100건. 포트폴리오·종목·토큰은 기록하지 않습니다. 사유는 허용 코드로만 남습니다.</p>
      {!state.audit.length && <p>아직 기록이 없습니다.</p>}
      <ul className="report-list">{state.audit.map((row, index) => <li key={index}>
        <div><strong>{auditLabel[row.event] ?? row.event}{row.detail ? ` · ${row.detail}` : ""}</strong>
          <small>{timestamp(row.created_at)} · 행위자 {emailOf(row.actor_id)}
            {" · 대상 "}{emailOf(row.target_id)}</small></div>
      </li>)}</ul>
    </section>}
  </>;
}

function MemberRow({member, period, busy, isOwner, onAction, run, reason}: {
  member: Member; period: "today" | "month" | "total"; busy: boolean;
  isOwner: boolean;
  onAction(member: Member, path: string, body?: unknown, method?: string): Promise<void>;
  run(action: () => Promise<unknown>): Promise<void>; reason: string;
}) {
  const overrides = member.quota.overrides;
  const [quota, setQuota] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(overrides).map(([key, value]) =>
      [key, value === null ? "" : key.endsWith("micro_usd")
        ? String(value / 1_000_000) : String(value)])));
  const usage = member.usage[period];
  const status = member.role === "admin" ? "소유자"
    : member.blocked ? "차단됨" : member.active ? "활성" : "비활성";
  const quotaField = (key: string, label: string, step = "1") => (
    <label key={key}>{label}<input type="number" min="0" step={step}
      value={quota[key] ?? ""} placeholder="기본값"
      onChange={e => setQuota({...quota, [key]: e.target.value})} /></label>);
  const saveQuota = () => run(() => api(`/admin/members/${member.id}/quota`, "PUT", {
    ...Object.fromEntries(Object.entries(quota).map(([key, value]) => [key,
      value.trim() === "" ? null : key.endsWith("micro_usd")
        ? Math.round(Number(value) * 1_000_000) : Math.round(Number(value))])),
    reason_code: reason}));
  return <li><div>
    <strong>{member.email}</strong>
    {member.trusted && <span className="tag">지인</span>}
    {member.byok_present && <span className="tag">BYOK</span>}
    {member.data_keys_present?.fred &&
      <span className="tag">FRED 키</span>}
    {member.data_keys_present?.dart &&
      <span className="tag">DART 키</span>}
    <small>{status}{member.deep_allowed ? " · 심층 분석 허용" : ""}
      {" · 가입 "}{when(member.created_at)}
      {" · 마지막 로그인 "}{when(member.last_login_at)}</small>
    <small>{member.invite
      ? `초대 계보: 발급 ${member.invite.issued_by_email ?? "기록 없음"}`
        + (member.invite.issued_at ? ` · ${timestamp(member.invite.issued_at)}` : "")
        + (member.invite.accepted_at ? ` · 수락 ${timestamp(member.invite.accepted_at)}` : "")
      : "초대 계보 없음 (소유자 또는 기록 이전 가입)"}</small>
    <small>사용량: 리포트 {usage.reports}건 · AI 작업 {usage.jobs}건
      {" · 토큰 "}{usage.tokens.toLocaleString("ko-KR")}
      {" · 추정 비용 "}{usd(usage.total_micro_usd)}
      (정산 {usd(usage.spent_micro_usd)} · 예약 {usd(usage.held_micro_usd)})</small>
    {member.byok_usage && (member.byok_present || member.byok_usage.jobs > 0) &&
      <small>BYOK(본인 부담, 이번 달): 작업 {member.byok_usage.jobs}건
        {" · 토큰 "}{member.byok_usage.tokens.toLocaleString("ko-KR")}
        {" · 정산 "}{usd(member.byok_usage.spent_micro_usd)}
        {" · 예약 "}{usd(member.byok_usage.held_micro_usd)}</small>}
    <small>쿼터: 일 작업 잔여 {member.quota.remaining.day_jobs}/
      {member.quota.effective.day_jobs} · 월 작업 잔여
      {" "}{member.quota.remaining.month_jobs}/{member.quota.effective.month_jobs}
      {" · 월 비용 소진율 "}{pct(member.quota.ratio.month_cost)}
      {" · 일 비용 소진율 "}{pct(member.quota.ratio.day_cost)}
      {member.quota.effective.month_tokens !== null
        && ` · 월 토큰 잔여 ${member.quota.remaining.month_tokens}`}</small>
    {!isOwner && <>
      <div className="actions">
        <button className="secondary" disabled={busy} onClick={() =>
          void onAction(member, "trusted", {enabled: !member.trusted}, "PUT")}>
          {member.trusted ? "지인 표시 해제" : "지인으로 표시"}</button>
        <button className="secondary" disabled={busy} onClick={() => {
          if (window.confirm("이 계정의 모든 세션을 폐기하고 진행 중 작업을 취소할까요? 재로그인은 가능합니다."))
            void onAction(member, "force-logout");
        }}>강제 로그아웃</button>
        {member.blocked
          ? <button className="secondary" disabled={busy} onClick={() =>
              void onAction(member, "unblock")}>차단 해제</button>
          : <button className="secondary" disabled={busy} onClick={() => {
              if (window.confirm("이 계정을 차단할까요? 재로그인과 작업 생성이 막힙니다."))
                void onAction(member, "block");
            }}>계정 차단</button>}
        {member.active && !member.blocked &&
          <button className="secondary" disabled={busy} onClick={() =>
            void onAction(member, "deep", {enabled: !member.deep_allowed}, "PUT")}>
            {member.deep_allowed ? "심층 권한 회수" : "심층 분석 허용"}</button>}
      </div>
      <form className="inline-form" onSubmit={e => {e.preventDefault(); void saveQuota();}}>
        {quotaField("quota_day_jobs", "일 작업 수")}
        {quotaField("quota_month_jobs", "월 작업 수")}
        {quotaField("quota_day_tokens", "일 토큰")}
        {quotaField("quota_month_tokens", "월 토큰")}
        {quotaField("quota_day_micro_usd", "일 비용 (USD)", "0.01")}
        {quotaField("quota_month_micro_usd", "월 비용 (USD)", "0.01")}
        <button type="submit" disabled={busy}>쿼터 저장 (빈칸=기본값, 0=차단)</button>
      </form>
    </>}
  </div></li>;
}
