// Pure dirty-state logic for the local manual portfolio form, kept
// separate from the component so the first-visit behaviour can be
// pinned by contract tests without a DOM renderer.
export type ManualPosition = {
  symbol: string; name: string; market: string; asset_type: string;
  quantity: string; price: string;
};
export type ManualSavedPortfolio = {
  revision: string | null; positions: ManualPosition[];
  usd_krw: string | null; quote_at: string | null;
};

export const emptyManualPosition = (): ManualPosition =>
  ({symbol: "", name: "", market: "NASDAQ", asset_type: "auto", quantity: "", price: ""});

const domestic = (market: string) => market === "KOSPI" || market === "KOSDAQ";
const fields = ["symbol", "name", "market", "asset_type", "quantity", "price"] as const;

// `savedTime` is the saved quote_at already formatted for the
// datetime-local input, matching how the form initialises `time`.
export function manualPortfolioDirty(
  rows: ManualPosition[], saved: ManualSavedPortfolio,
  fx: string, time: string, savedTime: string,
): boolean {
  // With nothing saved yet the form opens on one empty row. That
  // initial row is the baseline, not an unsaved change: comparing
  // against the empty saved list flagged every first visit as dirty
  // (status text plus a beforeunload warning) before any typing.
  // Typing makes it dirty; clearing back to the empty row clears it.
  const baseline = saved.positions.length ? saved.positions : [emptyManualPosition()];
  const rowsChanged = rows.length !== baseline.length ||
    rows.some((row, index) => fields.some(field => row[field] !== baseline[index][field]));
  const hasUSD = rows.some(row => !domestic(row.market));
  return rowsChanged ||
    (hasUSD && fx !== (saved.usd_krw ?? "")) ||
    time !== savedTime;
}
