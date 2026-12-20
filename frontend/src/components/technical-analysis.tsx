"use client";
import { Activity, AlertTriangle, Info, TrendingDown, TrendingUp, Minus } from "lucide-react";
import {
  TECHNICAL_ANALYSIS_DISCLAIMER,
  formatPriceHistoryDate,
  type TechnicalAnalysis,
  type TechnicalSignal,
} from "@/lib/data";

const confidenceLabels: Record<TechnicalSignal["confidence"], string> = {
  low: "낮음",
  medium: "보통",
  high: "높음",
};

/** Format a numeric indicator value, or "—" when it is absent.
 *  Missing values are never invented or filled in. */
function fmt(value: number | null | undefined, digits = 2): string {
  return typeof value === "number" && Number.isFinite(value)
    ? value.toLocaleString("ko-KR", { maximumFractionDigits: digits })
    : "—";
}

function TrendIcon({ label }: { label?: string | null }) {
  if (label === "uptrend" || label === "상승") return <TrendingUp size={15} />;
  if (label === "downtrend" || label === "하락") return <TrendingDown size={15} />;
  return <Minus size={15} />;
}

function IndicatorRow({ name, value, note }: { name: string; value: string; note?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-slate-100 py-2 last:border-0">
      <span className="text-sm text-slate-600">{name}</span>
      <span className="text-right">
        <strong className="tabular-nums text-sm text-slate-900">{value}</strong>
        {note && <span className="ml-2 text-xs text-slate-500">{note}</span>}
      </span>
    </div>
  );
}

function SignalCard({ signal }: { signal: TechnicalSignal }) {
  return (
    <article className="rounded-lg border border-slate-200 bg-white p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong className="text-sm text-slate-900">{signal.indicator}</strong>
        <span className="flex gap-2">
          <span className="quiet-badge">신뢰도 {confidenceLabels[signal.confidence] ?? signal.confidence}</span>
          <span className="quiet-badge">{signal.timeframe}</span>
        </span>
      </div>
      <p className="mt-1.5 text-sm leading-6 text-slate-700">{signal.observation}</p>
      <p className="mt-1 text-xs leading-5 text-slate-500">
        <span className="font-medium text-slate-600">조건: </span>
        {signal.condition}
      </p>
    </article>
  );
}

export function TechnicalAnalysisSection({
  data,
  symbol,
}: {
  /** One ticker's technical-analysis result. Null/undefined means no data
   *  was produced for this ticker — shown as "insufficient data", never guessed. */
  data?: TechnicalAnalysis | null;
  /** Fallback ticker label when `data` itself is absent. */
  symbol?: string;
}) {
  const ticker = data?.symbol ?? symbol ?? "—";
  const status = data?.status;
  const ind = data?.indicators;
  const hasAnyIndicator =
    !!ind &&
    (ind.rsi_14 != null ||
      ind.macd?.macd != null ||
      ind.ma?.ma20 != null ||
      ind.ma?.ma50 != null ||
      ind.ma?.ma200 != null ||
      ind.bollinger?.upper != null ||
      ind.volume?.avg_volume_20 != null);
  const insufficient =
    !data || status === "failed" || (!hasAnyIndicator && !(data.signals?.length ?? 0));

  return (
    <section className="panel mt-4" aria-label={`${ticker} 기술적 분석`}>
      <div className="panel-heading">
        <div>
          <h2>기술적 분석 · {ticker}</h2>
          <p>
            {data?.as_of
              ? `기준 ${formatPriceHistoryDate(data.as_of)}`
              : "기준일 미확인"}
            {typeof data?.data_points === "number" ? ` · 데이터 ${data.data_points}개` : ""}
            {data?.price_basis ? ` · ${data.price_basis}` : ""}
            {data?.currency ? ` · ${data.currency}` : ""}
          </p>
        </div>
        <span className="quiet-badge">
          {status === "completed" ? "완료" : status === "partial" ? "부분 완료" : status === "failed" ? "실패" : "관측 신호"}
        </span>
      </div>

      {insufficient ? (
        <div className="notice error-notice m-4" role="status">
          <AlertTriangle size={18} />
          <span>
            <strong>데이터 부족으로 기술적 분석을 표시할 수 없습니다.</strong>
            {data?.reason ? ` ${data.reason}` : " 충분한 가격·거래량 데이터가 확보되지 않았습니다."}
            {data?.missing_items?.length
              ? ` 부족한 항목: ${data.missing_items.join(", ")}`
              : ""}
          </span>
        </div>
      ) : (
        <div className="grid gap-4 p-4 md:grid-cols-2">
          <div>
            <h3 className="mb-1 flex items-center gap-1.5 text-sm font-semibold text-slate-900">
              <Activity size={15} /> 지표
            </h3>
            <IndicatorRow name="RSI (14일)" value={fmt(ind?.rsi_14)} note={ind?.rsi_14 == null ? "데이터 부족" : undefined} />
            <IndicatorRow
              name="MACD"
              value={`${fmt(ind?.macd?.macd)} / ${fmt(ind?.macd?.signal)}`}
              note={`히스토그램 ${fmt(ind?.macd?.histogram)}`}
            />
            <IndicatorRow
              name="이동평균 (20 / 50 / 200일)"
              value={`${fmt(ind?.ma?.ma20)} / ${fmt(ind?.ma?.ma50)} / ${fmt(ind?.ma?.ma200)}`}
            />
            <IndicatorRow
              name="볼린저 밴드 (상단 / 중심 / 하단)"
              value={`${fmt(ind?.bollinger?.upper)} / ${fmt(ind?.bollinger?.middle)} / ${fmt(ind?.bollinger?.lower)}`}
              note={`밴드폭 ${fmt(ind?.bollinger?.bandwidth, 4)}`}
            />
            <IndicatorRow
              name="거래량 (20일 평균 / 비율)"
              value={`${fmt(ind?.volume?.avg_volume_20, 0)} / ${fmt(ind?.volume?.volume_ratio)}배`}
            />
            <IndicatorRow
              name="추세"
              value={ind?.trend?.trend_label ?? "—"}
              note={[ind?.trend?.ma_alignment, ind?.trend?.price_vs_ma200].filter(Boolean).join(" · ") || undefined}
            />
            <IndicatorRow
              name="지지 / 저항"
              value={`${fmt(ind?.support_resistance?.support)} / ${fmt(ind?.support_resistance?.resistance)}`}
              note={ind?.support_resistance?.window_sessions
                ? `최근 ${ind.support_resistance.window_sessions}거래일 종가 극값`
                : undefined}
            />
          </div>

          <div>
            <h3 className="mb-2 flex items-center gap-1.5 text-sm font-semibold text-slate-900">
              <TrendIcon label={ind?.trend?.trend_label} /> 관측 신호
              <span className="quiet-badge">{data?.signals?.length ?? 0}개</span>
            </h3>
            {data?.signals?.length ? (
              <div className="grid gap-2">
                {data.signals.map((s, i) => (
                  <SignalCard key={`${s.indicator}-${i}`} signal={s} />
                ))}
              </div>
            ) : (
              <p className="text-sm leading-6 text-slate-500">
                표시할 관측 신호가 없습니다. 지표 데이터가 부족하거나 신호 조건에 해당하지 않았습니다.
              </p>
            )}
            {data?.reason && status === "partial" && (
              <p className="mt-3 text-xs leading-5 text-amber-700">
                <AlertTriangle size={13} className="mr-1 inline" />
                부분 완료: {data.reason}
              </p>
            )}
            {!!data?.missing_items?.length && (
              <p className="mt-1 text-xs leading-5 text-slate-500">
                부족한 항목: {data.missing_items.join(", ")}
              </p>
            )}
          </div>
        </div>
      )}

      {!!data?.warnings?.length && (
        <ul className="mx-4 mb-2 list-disc pl-5 text-xs leading-5 text-amber-700">
          {data.warnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      )}

      <p className="mx-4 mb-4 flex gap-1.5 text-xs leading-5 text-slate-500">
        <Info size={14} className="mt-0.5 shrink-0" />
        {data?.disclaimer ?? TECHNICAL_ANALYSIS_DISCLAIMER}
      </p>
    </section>
  );
}
