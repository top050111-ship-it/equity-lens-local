import { useEffect, useRef, useState } from "react";
import { api, describe, timestamp, validAdminState, validInvite } from "./client";

type Member = {id: string; email: string; active: boolean; deep_allowed: boolean};
type Invitation = {id: string; email: string; expires_at: number; revoked: boolean; accepted_by: string | null};
type AuditRow = {created_at: number; actor_id: string | null; target_id: string | null;
  event: string; detail: string | null};
type AdminState = {
  members: Member[]; invites: Invitation[]; provider: string; ai_enabled: boolean;
  usage: {kind: string; jobs: number; spent_micro_usd: number; held_micro_usd: number}[];
  queue: Record<string, number>; audit: AuditRow[];
};
const auditLabel: Record<string, string> = {
  invite_issued: "초대 발급", invite_revoked: "초대 철회", member_revoked: "멤버 철회",
  ai_switch: "AI 스위치", account_deleted: "계정 삭제", account_export: "계정 내보내기",
  report_export: "보고서 내보내기", consent_recorded: "약관 동의",
};

export type InviteDraft = {email: string; code: string};

// The invite draft (including a freshly issued one-time code, which the
// server cannot show again) lives in the workspace so switching tabs
// does not lose it; the workspace also guards logout/page close.
export function Admin({refreshProfile, invite, setInvite}: {
  refreshProfile: () => Promise<void>;
  invite: InviteDraft;
  setInvite(invite: InviteDraft): void;
}) {
  const [state, setState] = useState<AdminState>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const {email, code} = invite;
  async function load() { setState(await api<AdminState>("/admin", "GET", undefined, validAdminState)); }
  useEffect(() => {load().catch(err => setError(describe(err)));}, []);
  async function run(action: () => Promise<unknown>) {
    if (busyRef.current) return;  // duplicate-submit guard
    busyRef.current = true; setBusy(true);
    setError("");
    try { await action(); await Promise.all([load(), refreshProfile()]); }
    catch (err) { setError(describe(err)); }
    finally { busyRef.current = false; setBusy(false); }
  }
  return <>
    <div className="heading"><div><h1>서비스 관리</h1><p>가입 초대, 분석 권한과 사용량을 관리합니다.</p></div></div>
    {error && <p role="alert" className="alert">{error}</p>}
    <section className="card">
      <h2>앱 초대 코드</h2>
      <p>24시간 동안 한 번 사용할 수 있는 이메일 전용 코드입니다. Sites 보기 권한은 Site 설정에서 관리합니다.</p>
      <form className="inline-form" onSubmit={e => {e.preventDefault(); void run(async () => {
        const issued = await api<{code: string}>("/admin/invites", "POST", {email}, validInvite);
        setInvite({email: "", code: issued.code});
      });}}>
        <label>초대 이메일<input type="email" value={email} onChange={e => setInvite({...invite, email: e.target.value})} required /></label>
        <button type="submit" disabled={busy}>일회용 코드 만들기</button>
      </form>
      {code && <div className="notice"><label>초대 코드<input readOnly value={code} onFocus={e => e.currentTarget.select()}/></label>
        <p role="alert" className="alert">이 코드는 다시 표시할 수 없습니다. 탭을 이동해도 이 화면에 남아 있지만
          로그아웃하거나 페이지를 닫으면 사라지니, 지금 복사해 전달하세요.</p>
        <button className="secondary" onClick={() => setInvite({...invite, code: ""})}>코드 닫기</button></div>}
      {!!state?.invites.length && <ul className="report-list">{state.invites.map(invite => <li key={invite.id}>
        <div><strong>{invite.email}</strong><small>{invite.revoked ? "철회됨" : invite.accepted_by ? "사용됨" : timestamp(invite.expires_at) + " 만료"}</small></div>
        {!invite.revoked && !invite.accepted_by && <button className="secondary" disabled={busy} onClick={() => void run(() =>
          api(`/admin/invites/${invite.id}`, "DELETE"))}>초대 철회</button>}
      </li>)}</ul>}
    </section>
    <section className="card"><h2>사용자 권한</h2>
      {!state?.members.length && <p>가입한 회원이 여기에 표시됩니다.</p>}
      <ul className="report-list">{state?.members.map(member => <li key={member.id}>
        <div><strong>{member.email}</strong><small>{!member.active ? "접근 철회됨" : member.deep_allowed ? "심층 분석 허용" : "기본 권한"}</small></div>
        {member.active && <div className="actions">
          <button className="secondary" disabled={busy} onClick={() => void run(() => api(`/admin/members/${member.id}/deep`, "PUT", {enabled: !member.deep_allowed}))}>
            {member.deep_allowed ? "심층 권한 회수" : "심층 분석 허용"}</button>
          <button className="secondary" disabled={busy} onClick={() => {
            if (window.confirm("이 계정의 접근과 진행 중인 작업을 철회할까요?"))
              void run(() => api(`/admin/members/${member.id}`, "DELETE"));
          }}>계정 접근 철회</button>
        </div>}
      </li>)}</ul>
    </section>
    {state && <section className="card">
      <div className="card-title"><h2>서비스 상태와 월 사용량</h2><span className="tag">{state.ai_enabled ? "AI 켜짐" : "AI 꺼짐"}</span></div>
      <p>대기 {state.queue.queued ?? 0}건 · 실행 {state.queue.running ?? 0}건</p>
      <ul className="sources">{state.usage.map(row => <li key={row.kind}>{row.kind === "summary" ? "요약" : "심층"} {row.jobs}건
        · 정산 ${(row.spent_micro_usd / 1_000_000).toFixed(4)} · 예약 ${(row.held_micro_usd / 1_000_000).toFixed(4)}</li>)}</ul>
      <button disabled={busy || state.provider === "disabled"} onClick={() => void run(() => api("/admin/ai", "PUT", {enabled: !state.ai_enabled}))}>
        {state.ai_enabled ? "AI 중지" : "모의 AI 시작"}</button>
    </section>}
    {state && <section className="card"><h2>감사 로그</h2>
      <p>최근 100건. 포트폴리오·종목·토큰은 기록하지 않습니다.</p>
      {!state.audit.length && <p>아직 기록이 없습니다.</p>}
      <ul className="report-list">{state.audit.map((row, index) => <li key={index}>
        <div><strong>{auditLabel[row.event] ?? row.event}{row.detail ? ` · ${row.detail}` : ""}</strong>
          <small>{timestamp(row.created_at)} · 행위자 {row.actor_id?.slice(0, 8) ?? "—"} · 대상 {row.target_id?.slice(0, 8) ?? "—"}</small></div>
      </li>)}</ul>
    </section>}
  </>;
}
