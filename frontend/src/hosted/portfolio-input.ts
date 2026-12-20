export const markets = ["KOSPI", "KOSDAQ", "NASDAQ", "NYSE", "AMEX"] as const;
export type Basis = "priced" | "value" | "weight";
export type Row = {
  symbol: string;
  market: string;
  currency: string;
  asset_type: "auto" | "company" | "fund";
  quantity?: string;
  price?: string;
  value_krw?: string;
  weight_pct?: string;
};
export type Portfolio = {basis: Basis; as_of: string; fx?: string; positions: Row[]};
export type SavedPortfolio = {revision: string; data: Portfolio};
export const currency = (market: string) => market === "KOSPI" || market === "KOSDAQ" ? "KRW" : "USD";
export const emptyRow = (): Row => ({symbol: "", market: "KOSPI", currency: "KRW", asset_type: "auto"});
const today = () => new Date().toISOString().slice(0, 10);
export const emptyPortfolio = (): Portfolio => ({basis: "priced", as_of: today(), positions: [emptyRow()]});
const amountKeys: Record<Basis, readonly (keyof Row)[]> = {
  priced: ["quantity", "price"], value: ["value_krw"], weight: ["weight_pct"],
};

type Input = Record<string, unknown>;
const object = (value: unknown): Input => {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("행 또는 파일의 구조를 확인하세요.");
  return value as Input;
};
const string = (value: unknown) => typeof value === "string" || typeof value === "number" ? String(value).trim() : "";

function dateOnly(value: unknown) {
  const date = string(value).slice(0, 10);
  const parsed = new Date(date + "T00:00:00Z");
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !Number.isFinite(parsed.valueOf()) ||
      parsed.toISOString().slice(0, 10) !== date || date > today() || date < "1900-01-01") {
    throw new Error("유효한 과거 또는 오늘 기준일을 입력하세요.");
  }
  return date;
}

function positive(value: unknown) {
  const amount = string(value).replace(/,/g, "");
  if (!/^\d{1,14}(?:\.\d{1,10})?$/.test(amount) || Number(amount) <= 0) {
    throw new Error("수량, 가격, 평가액과 비중에 0보다 큰 값을 입력하세요.");
  }
  return amount;
}

function weightUnits(value: string) {
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole) * 10_000_000_000n + BigInt(fraction.padEnd(10, "0"));
}

export function validatePortfolio(input: Portfolio): Portfolio {
  const {basis} = input;
  if (!(basis in amountKeys) || input.positions.length < 1 || input.positions.length > 30) {
    throw new Error("평가 방식을 선택하고 최대 30종목까지 입력하세요.");
  }
  const positions = input.positions.map((row) => {
    const symbol = string(row.symbol).toUpperCase(), market = string(row.market).toUpperCase();
    if (!markets.some(value => value === market)) throw new Error("지원 거래소를 선택하세요.");
    const expected = currency(market);
    const pattern = expected === "KRW" ? /^[0-9][A-Z0-9]{5}$/ : /^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$/;
    if (symbol.length > 24 || !pattern.test(symbol) || row.currency.toUpperCase() !== expected) {
      throw new Error("종목 코드, 거래소와 통화가 일치하는지 확인하세요.");
    }
    const entry: Row = {symbol, market, currency: expected,
                        asset_type: row.asset_type === "fund" || row.asset_type === "company" ? row.asset_type : "auto"};
    for (const key of amountKeys[basis]) {
      if (key === "quantity" || key === "price" || key === "value_krw" || key === "weight_pct") entry[key] = positive(row[key]);
    }
    return entry;
  });
  if (new Set(positions.map(row => row.symbol)).size !== positions.length) throw new Error("같은 종목은 한 행으로 합쳐 주세요.");
  if (basis === "weight" && positions.reduce((n, row) => n + weightUnits(row.weight_pct!), 0n) !== 100n * 10_000_000_000n) {
    throw new Error("입력한 전체 비중의 합계가 100%여야 합니다.");
  }
  const needsFx = basis === "priced" && positions.some(row => row.currency === "USD");
  return {basis, as_of: dateOnly(input.as_of), positions, ...(needsFx ? {fx: positive(input.fx)} : {})};
}

function readCsv(text: string) {
  const records: string[][] = [];
  let record: string[] = [], field = "", quoted = false, closed = false;
  for (let i = 0; i <= text.length; i++) {
    const char = text[i];
    if (quoted) {
      if (char === '"' && text[i + 1] === '"') { field += '"'; i++; }
      else if (char === '"') { quoted = false; closed = true; }
      else if (char === undefined) throw new Error("CSV 따옴표를 닫아 주세요.");
      else field += char;
    } else if (char === '"' && !field && !closed) {
      quoted = true;
    } else if (char === "," || char === "\r" || char === "\n" || char === undefined) {
      record.push(field.trim()); field = ""; closed = false;
      if (char === ",") continue;
      if (record.some(Boolean)) records.push(record);
      if (records.length > 31) throw new Error("CSV에 최대 30종목까지 담아 주세요.");
      record = [];
      if (char === "\r" && text[i + 1] === "\n") i++;
    } else if (char === '"' || closed) {
      throw new Error("CSV 구분자와 따옴표를 확인하세요.");
    } else field += char;
  }
  const headers = records.shift()?.map(value => value.toLowerCase()) ?? [];
  if (!records.length || new Set(headers).size !== headers.length ||
      !["market", "symbol", "currency", "as_of"].every(key => headers.includes(key))) {
    throw new Error("CSV에 market, symbol, currency, as_of 열을 넣어 주세요.");
  }
  const rows = records.map(row => {
    if (row.length !== headers.length) throw new Error("CSV 행의 열 개수가 다릅니다.");
    return Object.fromEntries(headers.map((header, index) => [header, row[index]]));
  });
  const checkShared = (key: string) => {
    if (new Set(rows.map(row => row[key] ?? "")).size > 1) throw new Error("파일의 기준일과 환율을 한 값으로 맞춰 주세요.");
  };
  checkShared("as_of");
  checkShared("usd_krw");
  return {positions: rows, as_of: rows[0].as_of, usd_krw: rows[0].usd_krw};
}

export function parsePortfolioFile(text: string, filename: string): Portfolio {
  if (new TextEncoder().encode(text).length > 262_144) throw new Error("256KB 이하의 파일을 선택하세요.");
  const content = text.replace(/^\uFEFF/, "");
  const input = object(filename.toLowerCase().endsWith(".csv") ? readCsv(content) : JSON.parse(content));
  const raw = input.snapshot ? object(input.snapshot) : input.data ? object(input.data) : input;
  if (!Array.isArray(raw.positions) || raw.positions.length === 0 || raw.positions.length > 30) {
    throw new Error("유효한 종목 1~30개가 있는 파일을 선택하세요.");
  }
  const entries = raw.positions.map(object);
  const rate = string(raw.usd_krw ?? (raw.fx && typeof raw.fx === "object" ? object(raw.fx).midRate : raw.fx));
  const requested = string(raw.basis);
  const all = (...keys: string[]) => entries.every(row => keys.every(key => Boolean(string(row[key]))));
  const normalized = entries.map(row => ({...row, value_krw: row.value_krw ?? row.val_krw}));
  const basis = requested === "priced" || requested === "value" || requested === "weight" ? requested
    : all("quantity", "price") && (rate || entries.every(row => currency(string(row.market).toUpperCase()) === "KRW")) ? "priced"
    : normalized.every(row => Boolean(string(row.value_krw))) ? "value"
    : all("weight_pct") ? "weight" : "priced";
  return validatePortfolio({
    as_of: dateOnly(raw.valuation_at ?? raw.quote_at ?? raw.as_of), basis, fx: rate || undefined,
    positions: normalized.map((row, index) => {
      const original = entries[index];
      const market = string(original.market).toUpperCase();
      return {symbol: string(original.symbol), market, currency: string(original.currency) || currency(market),
              asset_type: original.asset_type === "fund" || original.asset_type === "company" ? original.asset_type : "auto",
              quantity: string(original.quantity), price: string(original.price),
              value_krw: string(row.value_krw), weight_pct: string(original.weight_pct)};
    }),
  });
}
