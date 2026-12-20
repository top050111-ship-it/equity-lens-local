import { useEffect, useRef, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import { api, describe, isRecord, timestamp } from "./client";

// Data BYOK: the account's own FRED/OpenDART keys, write-only here.
// A key is sent once to the server, stored encrypted, and never
// read back, displayed, or kept in browser storage; only its
// presence and a short fingerprint return. Deep-report collection
// prefers the registered key over the operator key, and a rejected
// key surfaces as a named partial reason instead of silently
// falling back. Registration is available only when the operator
// enabled data BYOK (which requires server encryption); deletion
// stays available even after the feature is switched off.
type Provider = "fred" | "dart";
type KeyStatus = {provider: string; fingerprint: string;
  created_at: number; updated_at: number} | null;
type DataKeys = {enabled: boolean; encryption_enabled: boolean;
  operator: Record<Provider, boolean>;
  keys: Record<Provider, KeyStatus>};

const validKeyStatus = (value: unknown) => value === null ||
  (isRecord(value) && typeof value.fingerprint === "string" &&
   typeof value.updated_at === "number");
const validDataKeys = (value: unknown) => isRecord(value) &&
  typeof value.enabled === "boolean" &&
  isRecord(value.operator) &&
  typeof value.operator.fred === "boolean" &&
  typeof value.operator.dart === "boolean" &&
  isRecord(value.keys) &&
  validKeyStatus(value.keys.fred) && validKeyStatus(value.keys.dart);

const PROVIDERS: {id: Provider; title: string; label: string;
  description: string}[] = [
  {id: "fred", title: "FRED 거시 지표", label: "FRED API 키",
   description: "심층 보고서의 거시 지표(금리·물가·고용 등)를 이 키로 수집합니다."},
  {id: "dart", title: "OpenDART 공시", label: "OpenDART API 키",
   description: "한국 종목의 공식 공시·재무자료를 이 키로 수집합니다."},
];

export function Connections() {
  const [state, setState] = useState<DataKeys>();
  const [inputs, setInputs] = useState<Record<Provider, string>>(
    {fred: "", dart: ""});
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // Ref guard: state alone lets a same-tick double submit through
  // before the re-render disables the button.
  const busyRef = useRef(false);

  async function load() {
    setState(await api<DataKeys>("/data-keys", "GET", undefined,
                                 validDataKeys));
  }
  useEffect(() => {
    void load().catch(err => setError(describe(err)));
  }, []);

  async function run(action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError(""); setMessage("");
    try { await action(); }
    catch (err) { setError(describe(err)); }
    finally { busyRef.current = false; setBusy(false); }
  }

  return <>
    <div className="heading"><div><h1>데이터 연결</h1>
      <p>심층 보고서 수집에 쓸 개인 데이터 API 키를 관리합니다.</p></div></div>
    {error && <p className="alert" role="alert">{error}</p>}
    {message && <p className="notice" role="status">{message}</p>}
    {state && !state.enabled && <p className="notice" role="status">
      현재 운영자가 개인 데이터 키 등록을 켜지 않았습니다. 운영자 키가
      설정된 출처는 그 키로 수집합니다.
      {Object.values(state.keys).some(Boolean) &&
        " 등록된 키는 아래에서 삭제할 수 있습니다."}</p>}
    {state?.enabled && <p className="muted">
      등록한 키는 서버에 암호화되어 저장되고, 본인 심층 보고서 수집에서만
      해당 제공자에게 전송됩니다. 키 원문은 다시 표시되지 않으며,
      내보내기 파일에도 키와 지문이 포함되지 않습니다. 개인 키가
      운영자 키보다 먼저 사용되고, 키가 거부되면 운영자 키로 몰래
      대체하지 않고 사유를 적어 부분 완료로 표시합니다. 다만 이미 공유 캐시에 있는 공개 원본은 키 유효성과 무관하게 재사용될 수 있으며, 캐시만으로 수집이 끝난 보고서는 등록한 키가 검증되지 않았다고 표시합니다.</p>}
    <section className="provider-grid" aria-label="개인 데이터 키">
      {PROVIDERS.map(provider => {
        const status = state?.keys[provider.id] ?? null;
        const operator = state?.operator[provider.id] ?? false;
        const input = inputs[provider.id];
        return <article className="card" key={provider.id}>
          <div className="card-title">
            <h2><KeyRound size={17}/> {provider.title}</h2>
            <span className="tag">{status ? "개인 키 설정됨"
              : operator ? "운영자 키 사용" : "미설정"}</span>
          </div>
          <p>{provider.description}</p>
          {status
            ? <p>등록된 키 · 지문 {status.fingerprint} ·{" "}
                {timestamp(status.updated_at)} 갱신</p>
            : <p className="muted">{operator
                ? "개인 키를 등록하면 운영자 키보다 먼저 사용됩니다."
                : "개인 키가 없으면 공유 캐시에 있는 공개 원본만 재사용하고, 캐시에 없는 자료는 부분 완료로 표시됩니다."}</p>}
          {state?.enabled && <div className="actions">
            <input type="password" autoComplete="off" value={input}
              placeholder={provider.label} aria-label={provider.label}
              onChange={event => setInputs(current => ({
                ...current, [provider.id]: event.target.value}))}/>
            <button type="button" disabled={busy || input.trim().length < 16}
              onClick={() => void run(async () => {
                await api(`/data-keys/${provider.id}`, "PUT",
                          {api_key: input.trim()});
                setInputs(current => ({...current, [provider.id]: ""}));
                await load();
                setMessage(`${provider.title} 개인 키를 저장했습니다.`);
              })}>{status ? "키 교체" : "키 저장"}</button>
          </div>}
          {status && <div className="actions">
            <button type="button" className="secondary" disabled={busy}
              onClick={() => void run(async () => {
                await api(`/data-keys/${provider.id}`, "DELETE");
                await load();
                setMessage(`${provider.title} 개인 키를 삭제했습니다. ` +
                  "이후 수집부터 그 키를 사용하지 않습니다.");
              })}>키 삭제</button>
          </div>}
        </article>;
      })}
    </section>
    <section className="provider-grid" aria-label="제공처 상태">
      <article className="card"><h2><ShieldCheck size={17}/> SEC EDGAR</h2>
        <p>공개 공시 · 서비스 식별 및 합산 요청 제한 검증 후 운영자 설정으로 활성화합니다.</p></article>
      <article className="card"><h2>토스증권</h2>
        <p>보유 내역은 확인 가능한 CSV나 Equity Lens 파일에서 가져옵니다. 계좌 연결은 제공하지 않습니다.</p></article>
      <article className="card"><h2>가격·환율·뉴스</h2>
        <p>공급처별 조회·캐시·표시 권리를 확인한 뒤 운영자 설정으로 연결합니다.</p></article>
    </section>
  </>;
}
