import { useEffect, useRef, useState } from "react";
import { LockKeyhole, ShieldCheck } from "lucide-react";
import { describe } from "./client";
import { DeviceVault, SESSION_CHANGED } from "./vault";

export function Connections({account}: {account: string}) {
  const [, revision] = useState(0);
  const [vault] = useState(() => new DeviceVault(account, localStorage, () => revision(value => value + 1)));
  const [mode, setMode] = useState<"closed" | "setup" | "unlock">("closed");
  const [fakeKey, setFakeKey] = useState("");
  const [phrase, setPhrase] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // Ref guard: state alone lets a same-tick double submit through
  // before the re-render disables the button.
  const busyRef = useRef(false);
  const [dartChecked, setDartChecked] = useState(false);

  useEffect(() => {
    const onStorage = (event: StorageEvent) => { if (event.key === vault.slot || event.key === SESSION_CHANGED) vault.lock(); };
    const onExit = () => vault.lock(false);
    window.addEventListener("storage", onStorage);
    window.addEventListener("pagehide", onExit);
    return () => { window.removeEventListener("storage", onStorage); window.removeEventListener("pagehide", onExit); vault.lock(false); };
  }, [vault]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true); setError(""); setMessage("");
    try {
      if (mode === "setup") await vault.save(fakeKey, phrase);
      else await vault.unlock(phrase);
      setMode("closed"); setMessage("이 기기의 보관함을 해제했습니다.");
    } catch (err) { setError(describe(err)); }
    finally { setFakeKey(""); setPhrase(""); busyRef.current = false; setBusy(false); }
  }

  return <>
    <div className="heading"><div><h1>데이터 연결</h1><p>제공처 상태와 이 기기의 암호화 보관함을 관리합니다.</p></div></div>
    <section className="card">
      <div className="card-title"><h2><LockKeyhole size={19}/> FRED 보관함</h2><span className="tag">{vault.unlocked ? "해제됨" : vault.exists ? "잠김" : "설정 전"}</span></div>
      <p>이 단계에서는 <code>mock-fred-</code> 모의 키를 시험할 수 있습니다. 키는 이 기기의 브라우저에 암호문으로 저장됩니다.</p>
      <p className="muted">사이트 주소나 기기가 바뀌면 보관함을 새로 설정하세요. 암호 문구 복구 기능은 제공하지 않습니다. 해제 중에는 화면과 브라우저 접근을 관리하세요.</p>
      {error && <p className="alert" role="alert">{error}</p>}{message && <p className="notice" role="status">{message}</p>}
      {!vault.unlocked && mode === "closed" && <button onClick={() => {setError(""); setMessage(""); setMode(vault.exists ? "unlock" : "setup");}}>
        {vault.exists ? "보관함 해제" : "모의 키 등록"}</button>}
      {mode !== "closed" && <form onSubmit={submit} className="vault-form">
        {mode === "setup" && <label>FRED 모의 키<input type="password" autoComplete="off" value={fakeKey} onChange={e => setFakeKey(e.target.value)}/></label>}
        <label>암호 문구<input type="password" autoComplete="new-password" value={phrase} onChange={e => setPhrase(e.target.value)}/></label>
        <div className="actions"><button disabled={busy} type="submit">{mode === "setup" ? "암호화해 저장" : "해제 확인"}</button>
          <button disabled={busy} type="button" className="secondary" onClick={() => {setFakeKey(""); setPhrase(""); setMode("closed");}}>취소</button></div>
      </form>}
      {vault.unlocked && <div className="actions">
        <button className="secondary" onClick={() => {try {if (vault.checkFixture()) setMessage("모의 키 형식 확인 완료");} catch (err) {setError(describe(err));}}}>모의 연결 확인</button>
        <button className="secondary" onClick={() => {vault.lock(); setMessage("보관함을 잠갔습니다.");}}>잠그기</button>
      </div>}
      {vault.exists && <button className="text-button" onClick={() => {vault.remove(); setMode("closed"); setMessage("이 기기에서 보관함을 삭제했습니다.");}}>이 기기에서 키 삭제</button>}
    </section>
    <section className="provider-grid" aria-label="제공처 상태">
      <article className="card"><h2><ShieldCheck size={17}/> SEC EDGAR</h2><p>공개 공시 · 서비스 식별 및 합산 요청 제한 검증 후 활성화</p></article>
      <article className="card"><h2>OpenDART</h2><p>실키는 직접 호출 지원과 이용 조건을 확인한 뒤 설정할 수 있습니다.</p>
        <div className="actions"><button className="secondary" onClick={() => setDartChecked(true)}>모의 상태 확인</button></div>
        {dartChecked && <p role="status">합성 응답 확인 · 서버 전송 없음</p>}</article>
      <article className="card"><h2>토스증권</h2><p>보유 내역은 확인 가능한 CSV나 Equity Lens 파일에서 가져옵니다.</p></article>
      <article className="card"><h2>가격·환율·뉴스</h2><p>공급처별 조회·캐시·표시 권리를 확인한 뒤 연결합니다.</p></article>
    </section>
  </>;
}
