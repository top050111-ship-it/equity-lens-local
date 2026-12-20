import { useEffect, useRef, useState } from "react";
import { api, describe, isRecord, timestamp } from "./client";

// Stage 4 account self-service: own sessions and BYOK key status.
// The BYOK key is write-only here: it is sent once to the server
// (encrypted at rest) and never read back, displayed, or stored in
// browser storage. Only a short fingerprint comes back.
type SessionRow = {id: string; current: boolean;
  created_at: number | null; expires_at: number;
  device_label: string; network: string | null};
type ByokStatus = {enabled: boolean; key: {provider: string;
  fingerprint: string; created_at: number; updated_at: number} | null};

const validSessions = (value: unknown) => isRecord(value) &&
  Array.isArray(value.sessions) && value.sessions.every(row =>
    isRecord(row) && typeof row.id === "string" &&
    typeof row.current === "boolean" &&
    typeof row.device_label === "string");
const validByok = (value: unknown) => isRecord(value) &&
  typeof value.enabled === "boolean" &&
  (value.key === null || (isRecord(value.key) &&
    typeof value.key.fingerprint === "string"));

export function AccountPanels({byokEnabled, encryptionEnabled, confirmLogout, onLogout}: {
  byokEnabled?: boolean; encryptionEnabled?: boolean;
  // Workspace unsaved-work confirmation (requestLogout's check):
  // logging out the current session discards the draft/invite code
  // exactly like the sidebar logout, so it must ask first.
  confirmLogout(): boolean;
  onLogout(): Promise<boolean>;
}) {
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [byok, setByok] = useState<ByokStatus>();
  const [keyInput, setKeyInput] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);

  async function load() {
    const [sessionData, byokData] = await Promise.all([
      api<{sessions: SessionRow[]}>("/sessions", "GET", undefined,
                                    validSessions),
      api<ByokStatus>("/byok", "GET", undefined, validByok),
    ]);
    setSessions(sessionData.sessions);
    setByok(byokData);
  }
  useEffect(() => { void load().catch(err => setError(describe(err))); }, []);

  async function run(action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError(""); setNotice("");
    try { await action(); }
    catch (err) { setError(describe(err)); }
    finally { busyRef.current = false; setBusy(false); }
  }

  return <>
    {error && <p role="alert" className="alert">{error}</p>}
    {notice && <p role="status" className="notice">{notice}</p>}
    <section className="card"><h2>로그인 세션</h2>
      <p className="muted">현재 계정의 활성 세션입니다. 모르는 기기가 있으면
        해당 세션을 종료하거나 다른 세션을 모두 로그아웃하세요.
        세션을 종료하면 그 세션에서 시작된 진행 중 작업도 취소됩니다.</p>
      <ul className="report-list">{sessions.map(row => <li key={row.id}>
        <div><strong>{row.device_label}{row.current ? " · 현재 세션" : ""}</strong>
          <small>{row.created_at ? timestamp(row.created_at) + " 로그인 · " : ""}
            {timestamp(row.expires_at)} 만료
            {row.network ? ` · 네트워크 ${row.network}` : ""}</small></div>
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void run(async () => {
            // Confirm before revoking: afterwards there is no way
            // back to the unsaved draft this logout discards.
            if (row.current && !confirmLogout()) return;
            await api(`/sessions/${row.id}`, "DELETE");
            if (row.current) { await onLogout(); return; }
            await load(); setNotice("세션을 종료했습니다.");
          })}>{row.current ? "이 세션 로그아웃" : "세션 종료"}</button>
      </li>)}</ul>
      {sessions.length > 1 && <div className="actions">
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void run(async () => {
            const result = await api<{revoked: number}>(
              "/sessions/revoke-others", "POST", {confirm: true});
            await load();
            setNotice(`다른 세션 ${result.revoked}개를 로그아웃했습니다.`);
          })}>다른 세션 모두 로그아웃</button>
      </div>}
    </section>

    <section className="card"><h2>개인 API 키 (BYOK)</h2>
      {!byokEnabled && !byok?.key && <p className="muted">
        현재 운영자가 개인 API 키 사용을 켜지 않았습니다.</p>}
      {byok?.key && <p>등록된 키 · 지문 {byok.key.fingerprint} ·{" "}
        {timestamp(byok.key.updated_at)} 갱신. 키 원문은 다시 표시되지
        않으며, BYOK로 실행한 작업에서만 제공자에게 전송됩니다.</p>}
      {byokEnabled && <>
        <p className="muted">자기 모델 제공자 키로 AI 분석 비용을 직접
          부담합니다. 키는 서버에 암호화되어 저장되고 운영자 비용과
          섞이지 않습니다. 제공자 쪽 사용 한도 설정을 권장합니다.</p>
        <div className="actions">
          <input type="password" autoComplete="off" value={keyInput}
            placeholder="제공자 API 키" aria-label="제공자 API 키"
            onChange={event => setKeyInput(event.target.value)} />
          <button type="button" disabled={busy || keyInput.length < 20}
            onClick={() => void run(async () => {
              await api("/byok", "PUT", {api_key: keyInput.trim()});
              setKeyInput("");
              await load(); setNotice("개인 API 키를 저장했습니다.");
            })}>{byok?.key ? "키 교체" : "키 저장"}</button>
        </div>
      </>}
      {byok?.key && <div className="actions">
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void run(async () => {
            await api("/byok", "DELETE");
            await load();
            setNotice("개인 API 키를 삭제했습니다. 대기 중인 BYOK 작업은 취소됐고 이후 BYOK 작업은 실행되지 않습니다.");
          })}>키 삭제</button>
      </div>}
      <p className="muted">저장 데이터 암호화: {encryptionEnabled
        ? "켜짐 (포트폴리오·보고서 내용과 개인 API 키 대상. 이메일·세션·원장 등 운영 메타데이터는 평문이며, 데이터베이스·백업 유출 대비일 뿐 운영자 열람을 막는 장치는 아닙니다. 기존 평문 행이 남아 있으면 약관에 전환 중으로 고지됩니다)"
        : "꺼짐 (평문 저장 — 약관 고지 참조)"}</p>
    </section>
  </>;
}
