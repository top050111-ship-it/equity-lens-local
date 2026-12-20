import { useRef, useState } from "react";
import { FileUp, Plus, Save, Trash2 } from "lucide-react";
import { type Basis, type ParsedPortfolioFile, type Portfolio, type Row, type SavedPortfolio,
         ACCOUNT_EXPORT_MAX_BYTES, currency, emptyRow, markets, parsePortfolioFileDetailed,
         validatePortfolio } from "./portfolio-input";
import { describe } from "./client";

const basisLabel: Record<Basis, string> = {priced: "수량과 가격", value: "종목별 원화 평가액", weight: "비중만"};

// The draft lives in the workspace, not in this panel: switching tabs
// unmounts the panel and must not lose unsaved edits. `dirty` is the
// workspace's comparison against the last saved (or initial) portfolio.
export function PortfolioPanel({saved, draft, setDraft, dirty, preview, setPreview, save, remove, generate}: {
  saved: SavedPortfolio | null;
  draft: Portfolio;
  setDraft(data: Portfolio): void;
  dirty: boolean;
  preview: ParsedPortfolioFile | null;
  setPreview(preview: ParsedPortfolioFile | null): void;
  save(data: Portfolio): Promise<SavedPortfolio>;
  remove(): Promise<void>;
  generate(revision?: string): Promise<void>;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmGenerate, setConfirmGenerate] = useState(false);

  function updateRow(index: number, patch: Partial<Row>) {
    setDraft({...draft, positions: draft.positions.map((row, i) => i === index ? {...row, ...patch} : row)});
  }

  async function run(action: () => Promise<void>) {
    // duplicate-submit guard on the ref: state alone lets a same-tick
    // double submit through before the re-render disables buttons.
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError("");
    try { await action(); } catch (err) { setError(describe(err)); }
    finally { busyRef.current = false; setBusy(false); }
  }

  async function fileInput(file?: File) {
    if (!file) return;
    setError(""); setPreview(null);
    try {
      // Only the absolute ceiling is checked before reading: whether
      // the 256KB portfolio limit or the 12MB account-export limit
      // applies depends on the file's shape, which
      // parsePortfolioFileDetailed judges after parsing.
      if (file.size > ACCOUNT_EXPORT_MAX_BYTES) {
        throw new Error("12MB 이하의 파일을 선택하세요. 계정 내보내기 파일도 12MB를 넘으면 가져올 수 없습니다.");
      }
      if (!/\.(json|csv)$/i.test(file.name)) throw new Error("Equity Lens JSON 또는 CSV 파일을 선택하세요.");
      setPreview(parsePortfolioFileDetailed(await file.text(), file.name));
    } catch (err) { setError(err instanceof SyntaxError ? "JSON 파일 형식을 확인하세요." : describe(err)); }
  }

  function requestGenerate() {
    // A report is generated from the saved revision only. With unsaved
    // edits that would silently report the old portfolio, so ask first.
    if (dirty) { setConfirmGenerate(true); return; }
    if (saved) void run(() => generate());
  }

  return <>
    <div className="heading">
      <div><h1>내 포트폴리오</h1><p>보유 내역을 입력하고 입력 기준일의 평가액과 비중을 확인하세요.</p></div>
      <label className="button secondary upload"><FileUp size={17}/> 파일 가져오기
        <input aria-label="파일 가져오기" type="file" accept=".json,.csv" onChange={event => {
          void fileInput(event.currentTarget.files?.[0]); event.currentTarget.value = "";
        }} />
      </label>
    </div>
    {error && <p role="alert" className="alert">{error}</p>}
    {preview && <section className="card" aria-label="파일 미리보기">
      <h2>파일 미리보기</h2><p>{preview.portfolio.as_of} · {basisLabel[preview.portfolio.basis]} · {preview.portfolio.positions.length}종목</p>
      {preview.warnings.map(warning => <p key={warning} role="alert" className="alert">{warning}</p>)}
      <div className="table-wrap"><table><thead><tr><th>종목</th><th>시장</th><th>통화</th><th>입력값</th></tr></thead><tbody>
        {preview.portfolio.positions.map(row => <tr key={row.symbol}><td>{row.symbol}</td><td>{row.market}</td><td>{row.currency}</td>
          <td>{preview.portfolio.basis === "priced" ? `${row.quantity} × ${row.price}` : (row.value_krw ?? row.weight_pct)}</td></tr>)}
      </tbody></table></div>
      <div className="actions"><button type="button" onClick={() => {
        // Applying replaces the whole draft; unsaved edits would be
        // lost silently, so confirm first when dirty.
        if (dirty && !window.confirm(
          "저장되지 않은 편집 내용이 있습니다. 미리보기를 적용하면 현재 편집 내용이 파일 내용으로 교체됩니다. 계속할까요?")) return;
        setDraft(preview.portfolio); setPreview(null);
      }}>미리보기 적용</button>
        <button type="button" className="secondary" onClick={() => setPreview(null)}>취소</button></div>
      <p className="muted">편집 화면에서 저장을 눌러야 보유 내역이 바뀝니다.</p>
    </section>}
    <form className="card" onSubmit={event => {event.preventDefault(); void run(async () => { await save(validatePortfolio(draft)); });}}>
      <div className="card-title"><h2>보유 종목</h2>
        <span className="tag" role="status">{dirty ? "저장되지 않은 변경 있음" : saved ? "저장됨" : "저장 전"}</span></div>
      {dirty && <p className="muted">탭을 이동해도 편집 내용은 유지되지만, 저장하기 전에는 보고서와 내보내기에 반영되지 않습니다.</p>}
      <div className="form-grid">
        <label>평가 기준일<input type="date" value={draft.as_of} onChange={e => setDraft({...draft, as_of: e.target.value})}/></label>
        <label>평가 방식<select value={draft.basis} onChange={e => setDraft({...draft, basis: e.target.value as Basis})}>
          {Object.entries(basisLabel).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
        {draft.basis === "priced" && draft.positions.some(row => row.currency === "USD") &&
          <label>USD/KRW 환율<input inputMode="decimal" value={draft.fx ?? ""} onChange={e => setDraft({...draft, fx: e.target.value})}/></label>}
      </div>
      <div className="table-wrap editor"><table><thead><tr><th>종목 코드</th><th>거래소</th><th>통화</th><th>자산 유형</th>
        {draft.basis === "priced" ? <><th>수량</th><th>주당 가격</th></> : <th>{draft.basis === "value" ? "원화 평가액" : "비중 (%)"}</th>}
        <th><span className="sr-only">삭제</span></th></tr></thead><tbody>
        {draft.positions.map((row, i) => <tr key={i}>
          <td><input aria-label={`종목 코드 ${i + 1}`} value={row.symbol} onChange={e => updateRow(i, {symbol: e.target.value.toUpperCase()})}/></td>
          <td><select aria-label={`거래소 ${i + 1}`} value={row.market}
              onChange={e => updateRow(i, {market: e.target.value, currency: currency(e.target.value)})}>
            {markets.map(market => <option key={market}>{market}</option>)}</select></td>
          <td>{row.currency}</td>
          <td><select aria-label={`자산 유형 ${i + 1}`} value={row.asset_type}
            onChange={e => updateRow(i, {asset_type: e.target.value as Row["asset_type"]})}>
            <option value="auto">자동</option><option value="company">주식</option><option value="fund">ETF</option>
          </select></td>
          {draft.basis === "priced" ?
            <><td><input aria-label={`수량 ${i + 1}`} inputMode="decimal" value={row.quantity ?? ""} onChange={e => updateRow(i, {quantity: e.target.value})}/></td>
             <td><input aria-label={`주당 가격 ${i + 1}`} inputMode="decimal" value={row.price ?? ""} onChange={e => updateRow(i, {price: e.target.value})}/></td></>
            : draft.basis === "value" ?
              <td><input aria-label={`원화 평가액 ${i + 1}`} inputMode="decimal" value={row.value_krw ?? ""} onChange={e => updateRow(i, {value_krw: e.target.value})}/></td>
              : <td><input aria-label={`비중 ${i + 1}`} inputMode="decimal" value={row.weight_pct ?? ""} onChange={e => updateRow(i, {weight_pct: e.target.value})}/></td>}
          <td><button className="icon secondary" type="button" aria-label={`종목 ${i + 1} 삭제`} disabled={draft.positions.length === 1}
            onClick={() => setDraft({...draft, positions: draft.positions.filter((_, index) => index !== i)})}><Trash2 size={16}/></button></td>
        </tr>)}
      </tbody></table></div>
      <div className="actions"><button type="button" className="secondary" disabled={draft.positions.length >= 30}
        onClick={() => setDraft({...draft, positions: [...draft.positions, emptyRow()]})}><Plus size={16}/>종목 추가</button>
        <button disabled={busy} type="submit"><Save size={16}/>포트폴리오 저장</button></div>
    </form>
    <section className="card">
      <h2>기본 보고서</h2>
      <p>저장한 내역에서 원화 평가액, 비중과 집중도를 계산합니다. 검증된 공통 이력이 있으면 수익률 시나리오를 표시합니다.</p>
      {dirty && <p role="alert" className="alert">저장되지 않은 변경이 있습니다. 탭을 오가는 동안은 유지되지만, 새로고침하거나 페이지를 떠나면 사라집니다. 보고서는 저장한 내역으로만 생성됩니다.</p>}
      <div className="actions">
        <button disabled={(!saved && !dirty) || busy} onClick={requestGenerate}>기본 보고서 생성·저장</button>
        {saved && !confirmDelete && <button className="secondary" disabled={busy} onClick={() => setConfirmDelete(true)}>포트폴리오 삭제</button>}
        {confirmDelete && <><button className="danger" disabled={busy} onClick={() => void run(remove)}>삭제 확인</button>
          <button className="secondary" onClick={() => setConfirmDelete(false)}>취소</button></>}
      </div>
      {confirmGenerate && <div className="notice" role="alert">
        <p>저장되지 않은 변경은 보고서에 반영되지 않습니다. 먼저 저장하고 생성할까요?</p>
        <div className="actions">
          <button disabled={busy} onClick={() => void run(async () => {
            const stored = await save(validatePortfolio(draft));
            setConfirmGenerate(false);
            await generate(stored.revision);
          })}>저장하고 생성</button>
          {saved && <button className="secondary" disabled={busy} onClick={() => {
            setConfirmGenerate(false); void run(() => generate());
          }}>저장본으로 생성</button>}
          <button className="secondary" onClick={() => setConfirmGenerate(false)}>취소</button>
        </div>
      </div>}
    </section>
  </>;
}
