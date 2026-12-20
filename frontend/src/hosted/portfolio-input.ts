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
// Valuation dates are Korean calendar dates. Deriving "today" or a
// date-only value from UTC shifts the date for KST mornings and for
// timestamps near midnight, so both go through Asia/Seoul explicitly.
export function seoulDate(moment: Date): string {
  const parts = new Intl.DateTimeFormat("en-US", {timeZone: "Asia/Seoul",
    year: "numeric", month: "2-digit", day: "2-digit"}).formatToParts(moment);
  const part = (type: string) => parts.find(item => item.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}
const today = () => seoulDate(new Date());
export const emptyPortfolio = (): Portfolio => ({basis: "priced", as_of: today(), positions: [emptyRow()]});

// Draft dirtiness: structural equality ignoring key order and empty
// optional fields, so re-typing the saved value is not a change.
const canonical = (value: unknown): unknown => Array.isArray(value) ? value.map(canonical)
  : value && typeof value === "object"
    ? Object.fromEntries(Object.entries(value as Record<string, unknown>)
        .filter(([, item]) => item !== undefined && item !== "")
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([key, item]) => [key, canonical(item)]))
    : value;
export const samePortfolio = (a: Portfolio, b: Portfolio) =>
  JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));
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
  const text = string(value);
  let date: string;
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) {
    date = text;
  } else if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(text) && /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    // A timestamp with an offset names an instant; its Korean calendar
    // date is the valuation date. Slicing the first ten characters
    // (the UTC or source-zone date) shifts it by a day near midnight.
    const parsed = new Date(text);
    if (!Number.isFinite(parsed.valueOf())) throw new Error("유효한 과거 또는 오늘 기준일을 입력하세요.");
    date = seoulDate(parsed);
  } else if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(text)) {
    date = text.slice(0, 10); // no offset: the written wall-clock date
  } else {
    throw new Error("유효한 과거 또는 오늘 기준일을 입력하세요.");
  }
  const parsed = new Date(date + "T00:00:00Z");
  if (!Number.isFinite(parsed.valueOf()) || parsed.toISOString().slice(0, 10) !== date ||
      date > today() || date < "1900-01-01") {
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

export type ParsedPortfolioFile = {portfolio: Portfolio; warnings: string[]};

// Unwrap the shapes this product itself produces, so an export can be
// restored by the matching import: the hosted account export
// ({portfolio: {revision, data}, reports, jobs}), a hosted report JSON
// ({snapshot, basic, ...}), a legacy local snapshot, or a bare
// portfolio. Anything dropped on the way in is named in warnings.
function unwrap(input: Input): {raw: Input; warnings: string[]} {
  const warnings: string[] = [];
  if ("portfolio" in input) {
    if (!input.portfolio) {
      throw new Error("내보낸 파일에 저장된 포트폴리오가 없습니다. 보고서만으로는 포트폴리오를 복원할 수 없습니다.");
    }
    const saved = object(input.portfolio);
    if (Array.isArray(input.reports) || Array.isArray(input.jobs)) {
      warnings.push("계정 내보내기 파일에서 포트폴리오만 가져옵니다. 보고서와 작업 기록은 복원되지 않습니다.");
    }
    return {raw: saved.data ? object(saved.data) : saved, warnings};
  }
  if (input.snapshot) {
    if (input.basic || input.id) warnings.push("보고서 파일의 스냅샷에서 포트폴리오를 가져옵니다.");
    return {raw: object(input.snapshot), warnings};
  }
  return {raw: input.data ? object(input.data) : input, warnings};
}

const basisNoun: Record<Basis, string> = {priced: "수량·가격", value: "원화 평가액", weight: "비중"};

function formatWeightUnits(units: bigint): string {
  const whole = units / 10_000_000_000n;
  const fraction = (units % 10_000_000_000n).toString().padStart(10, "0").replace(/0+$/, "");
  return fraction ? `${whole}.${fraction}` : `${whole}`;
}

// Import size limits. A bare portfolio file is tiny (at most 30 rows),
// so it stays capped at 256KB. An account export also carries every
// report body and job record, so it grows past 256KB after a handful
// of reports; it gets the same finite 12MB ceiling as the local
// workspace import (backend/server.py MAX_BYTES, connections.tsx).
// Only the portfolio inside an export is validated and restored;
// reports and jobs are dropped with a warning (see unwrap), so the
// larger ceiling never admits a larger portfolio.
export const PORTFOLIO_FILE_MAX_BYTES = 262_144;
export const ACCOUNT_EXPORT_MAX_BYTES = 12_000_000;

// The account-export shape produced by GET /account/export:
// {portfolio: {revision, data} | null, reports, jobs}. The size
// ceiling depends on this shape, so it must be judged after parsing,
// not by a blanket pre-check that rejects large exports unread.
const isAccountExport = (input: Input) => "portfolio" in input &&
  (input.portfolio === null || (typeof input.portfolio === "object" && !Array.isArray(input.portfolio))) &&
  (Array.isArray(input.reports) || Array.isArray(input.jobs));

export function parsePortfolioFileDetailed(text: string, filename: string): ParsedPortfolioFile {
  const bytes = new TextEncoder().encode(text).length;
  if (bytes > ACCOUNT_EXPORT_MAX_BYTES) {
    throw new Error("12MB 이하의 파일을 선택하세요. 계정 내보내기 파일도 12MB를 넘으면 가져올 수 없습니다.");
  }
  const content = text.replace(/^\uFEFF/, "");
  const input = object(filename.toLowerCase().endsWith(".csv") ? readCsv(content) : JSON.parse(content));
  if (bytes > PORTFOLIO_FILE_MAX_BYTES && !isAccountExport(input)) {
    throw new Error("256KB 이하의 파일을 선택하세요. 계정 내보내기 파일만 보고서 포함 12MB까지 허용됩니다.");
  }
  const {raw, warnings} = unwrap(input);
  if (!Array.isArray(raw.positions) || raw.positions.length === 0 || raw.positions.length > 30) {
    throw new Error("유효한 종목 1~30개가 있는 파일을 선택하세요.");
  }
  const entries = raw.positions.map(object);
  const rate = string(raw.usd_krw ?? (raw.fx && typeof raw.fx === "object" ? object(raw.fx).midRate : raw.fx));
  const requested = string(raw.basis);
  const all = (...keys: string[]) => entries.every(row => keys.every(key => Boolean(string(row[key]))));
  const normalized = entries.map(row => ({...row, value_krw: row.value_krw ?? row.val_krw}));
  const hasQuantityPrice = all("quantity", "price");
  const hasValue = normalized.every(row => Boolean(string(row.value_krw)));
  const hasWeight = all("weight_pct");
  const hasUsd = entries.some(row => currency(string(row.market).toUpperCase()) === "USD");
  let basis: Basis = requested === "priced" || requested === "value" || requested === "weight" ? requested
    : hasQuantityPrice && (rate || !hasUsd) ? "priced"
    : hasValue ? "value"
    : hasWeight ? "weight" : "priced";
  if (basis === "priced" && hasUsd && !rate) {
    // Quantity/price cannot be valued in KRW without a rate. Falling
    // back to value/weight discards them, so it is never silent: warn
    // in the preview, or refuse when there is nothing to fall back to.
    if (hasValue || hasWeight) {
      basis = hasValue ? "value" : "weight";
      warnings.push(`USD 종목의 환율이 파일에 없어 수량·가격 대신 ${basisNoun[basis]}으로 가져왔습니다. ` +
                    "수량과 가격은 반영되지 않습니다.");
    } else {
      throw new Error("USD 종목이 있는데 환율이 없어 수량·가격으로 가져올 수 없습니다. " +
                      "환율을 포함한 파일을 선택하세요.");
    }
  } else if (basis !== "priced" && hasQuantityPrice) {
    warnings.push(hasUsd && !rate
      ? `USD 종목의 환율이 파일에 없어 수량·가격 대신 ${basisNoun[basis]}으로 가져왔습니다. ` +
        "수량과 가격은 반영되지 않습니다."
      : `파일의 수량·가격은 반영되지 않고 ${basisNoun[basis]}으로 가져왔습니다.`);
  }
  if (basis === "weight" && hasValue && !hasQuantityPrice) {
    warnings.push("파일의 원화 평가액은 반영되지 않고 비중만 가져왔습니다.");
  }
  const positions: Row[] = normalized.map((row, index) => {
    const original = entries[index];
    const market = string(original.market).toUpperCase();
    return {symbol: string(original.symbol), market, currency: string(original.currency) || currency(market),
            asset_type: original.asset_type === "fund" || original.asset_type === "company" ? original.asset_type : "auto",
            quantity: string(original.quantity), price: string(original.price),
            value_krw: string(row.value_krw), weight_pct: string(original.weight_pct)};
  });
  if (basis === "weight") {
    // A report snapshot stores weights as floats, so their decimal sum
    // can miss 100 by a rounding hair. Adjust the largest row by that
    // hair (with a warning) instead of rejecting the restore; a real
    // mismatch still fails validation below.
    for (const row of positions) {
      // Float weights can carry more than the ten decimal places the
      // stored format allows; round them back before validating.
      const [whole, fraction = ""] = (row.weight_pct ?? "").split(".");
      if (fraction.length > 10) {
        let units = BigInt(whole) * 10_000_000_000n + BigInt(fraction.slice(0, 10));
        if (fraction[10] >= "5") units += 1n;
        row.weight_pct = formatWeightUnits(units);
      }
    }
    const units = positions.map(row => weightUnits(positive(row.weight_pct)));
    const diff = 100n * 10_000_000_000n - units.reduce((sum, unit) => sum + unit, 0n);
    if (diff !== 0n && diff <= 1_000_000n && diff >= -1_000_000n) {
      const largest = units.indexOf(units.reduce((max, unit) => unit > max ? unit : max, 0n));
      positions[largest] = {...positions[largest], weight_pct: formatWeightUnits(units[largest] + diff)};
      warnings.push("비중 합계를 100%로 맞추기 위해 가장 큰 종목의 비중을 미세 조정했습니다.");
    }
  }
  return {warnings, portfolio: validatePortfolio({
    as_of: dateOnly(raw.valuation_at ?? raw.quote_at ?? raw.as_of), basis, fx: rate || undefined,
    positions,
  })};
}

export function parsePortfolioFile(text: string, filename: string): Portfolio {
  return parsePortfolioFileDetailed(text, filename).portfolio;
}
