import { useEffect, useState } from "react";
import { api, describe, timestamp } from "./client";

type Member = {id: string; email: string; active: boolean; deep_allowed: boolean};
type Invitation = {id: string; email: string; expires_at: number; revoked: boolean; accepted_by: string | null};
type AdminState = {
  members: Member[]; invites: Invitation[]; provider: string; ai_enabled: boolean;
  usage: {kind: string; jobs: number; spent_micro_usd: number; held_micro_usd: number}[];
  queue: Record<string, number>;
};

export function Admin({refreshProfile}: {refreshProfile: () => Promise<void>}) {
  const [state, setState] = useState<AdminState>();
  const [email, setEmail] = useState("");
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  async function load() { setState(await api<AdminState>("/admin")); }
  useEffect(() => {load().catch(err => setError(describe(err)));}, []);
  async function run(action: () => Promise<unknown>) {
    setError("");
    try { await action(); await Promise.all([load(), refreshProfile()]); } catch (err) { setError(describe(err)); }
  }
  return <>
    <div className="heading"><div><h1>서비스 관리</h1><p>가입 초대, 분석 권한과 사용량을 관리합니다.</p></div></div>
    {error && <p role="alert" className="alert">{error}</p>}
    <section className="card">
      <h2>앱 초대 코드</h2>
      <p>24시간 동안 한 번 사용할 수 있는 이메일 전용 코드입니다. Sites 보기 권한은 Site 설정에서 관리합니다.</p>
      <form className="inline-form" onSubmit={e => {e.preventDefault(); void run(async () => {
        const invite = await api<{code: string}>("/admin/invites", "POST", {email});
        setCode(invite.code); setEmail("");
      });}}>
        <label>초대 이메일<input type="email" value={email} onChange={e => setEmail(e.target.value)} required /></label>
        <button type="submit">일회용 코드 만들기</button>
      </form>
      {code && <div className="notice"><label>초대 코드<input readOnly value={code} onFocus={e => e.currentTarget.select()}/></label>
        <button className="secondary" onClick={() => setCode("")}>코드 닫기</button></div>}
      {!!state?.invites.length && <ul className="report-list">{state.invites.map(invite => <li key={invite.id}>
        <div><strong>{invite.email}</strong><small>{invite.revoked ? "철회됨" : invite.accepted_by ? "사용됨" : timestamp(invite.expires_at) + " 만료"}</small></div>
        {!invite.revoked && !invite.accepted_by && <button className="secondary" onClick={() => void run(() =>
          api(`/admin/invites/${invite.id}`, "DELETE"))}>초대 철회</button>}
      </li>)}</ul>}
    </section>
    <section className="card"><h2>사용자 권한</h2>
      {!state?.members.length && <p>가입한 회원이 여기에 표시됩니다.</p>}
      <ul className="report-list">{state?.members.map(member => <li key={member.id}>
        <div><strong>{member.email}</strong><small>{!member.active ? "접근 철회됨" : member.deep_allowed ? "심층 분석 허용" : "기본 권한"}</small></div>
        {member.active && <div className="actions">
          <button className="secondary" onClick={() => void run(() => api(`/admin/members/${member.id}/deep`, "PUT", {enabled: !member.deep_allowed}))}>
            {member.deep_allowed ? "심층 권한 회수" : "심층 분석 허용"}</button>
          <button className="secondary" onClick={() => {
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
      <button disabled={state.provider === "disabled"} onClick={() => void run(() => api("/admin/ai", "PUT", {enabled: !state.ai_enabled}))}>
        {state.ai_enabled ? "AI 중지" : "모의 AI 시작"}</button>
    </section>}
  </>;
}
