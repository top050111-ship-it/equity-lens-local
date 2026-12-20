import { useState } from "react";
import { FileUp, Plus, Save, Trash2 } from "lucide-react";
import { type Basis, type Portfolio, type Row, type SavedPortfolio, currency, emptyPortfolio,
         emptyRow, markets, parsePortfolioFile, validatePortfolio } from "./portfolio-input";
import { describe } from "./client";

const basisLabel: Record<Basis, string> = {priced: "수량과 가격", value: "종목별 원화 평가액", weight: "비중만"};

export function PortfolioPanel({saved, save, remove, generate}: {
  saved: SavedPortfolio | null;
  save(data: Portfolio): Promise<void>;
  remove(): Promise<void>;
  generate(): Promise<void>;
}) {
  const [draft, setDraft] = useState<Portfolio>(() => saved?.data ?? emptyPortfolio());
  const [preview, setPreview] = useState<Portfolio | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  function updateRow(index: number, patch: Partial<Row>) {
    setDraft(current => ({...current, positions: current.positions.map((row, i) => i === index ? {...row, ...patch} : row)}));
  }

  async function run(action: () => Promise<void>) {
    setBusy(true); setError("");
    try { await action(); } catch (err) { setError(describe(err)); } finally { setBusy(false); }
  }

  async function fileInput(file?: File) {
    if (!file) return;
    setError(""); setPreview(null);
    try {
      if (file.size > 262_144) throw new Error("256KB 이하의 파일을 선택하세요.");
      if (!/\.(json|csv)$/i.test(file.name)) throw new Error("Equity Lens JSON 또는 CSV 파일을 선택하세요.");
      setPreview(parsePortfolioFile(await file.text(), file.name));
    } catch (err) { setError(err instanceof SyntaxError ? "JSON 파일 형식을 확인하세요." : describe(err)); }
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
      <h2>파일 미리보기</h2><p>{preview.as_of} · {basisLabel[preview.basis]} · {preview.positions.length}종목</p>
      <div className="table-wrap"><table><thead><tr><th>종목</th><th>시장</th><th>통화</th><th>입력값</th></tr></thead><tbody>
        {preview.positions.map(row => <tr key={row.symbol}><td>{row.symbol}</td><td>{row.market}</td><td>{row.currency}</td>
          <td>{preview.basis === "priced" ? `${row.quantity} × ${row.price}` : (row.value_krw ?? row.weight_pct)}</td></tr>)}
      </tbody></table></div>
      <div className="actions"><button type="button" onClick={() => {setDraft(preview); setPreview(null);}}>미리보기 적용</button>
        <button type="button" className="secondary" onClick={() => setPreview(null)}>취소</button></div>
      <p className="muted">편집 화면에서 저장을 눌러야 보유 내역이 바뀝니다.</p>
    </section>}
    <form className="card" onSubmit={event => {event.preventDefault(); void run(() => save(validatePortfolio(draft)));}}>
      <div className="card-title"><h2>보유 종목</h2><span className="tag">{saved ? "저장됨" : "저장 전"}</span></div>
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
      <div className="actions">
        <button disabled={!saved || busy} onClick={() => void run(generate)}>기본 보고서 생성·저장</button>
        {saved && !confirmDelete && <button className="secondary" onClick={() => setConfirmDelete(true)}>포트폴리오 삭제</button>}
        {confirmDelete && <><button className="danger" onClick={() => void run(remove)}>삭제 확인</button>
          <button className="secondary" onClick={() => setConfirmDelete(false)}>취소</button></>}
      </div>
    </section>
  </>;
}
