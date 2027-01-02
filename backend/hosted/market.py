"""Market-data interface: synthetic fixtures and stage 3 real sources."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from math import sin

from common import evidence, stamp
from price_history import YAHOO_SOURCE
from .portfolio import SYNTHETIC_SOURCE

FIXTURES = {"FAMALPHA": ("NASDAQ", "USD"), "FAMBETA": ("NYSE", "USD"), "010009": ("KOSPI", "KRW")}


class MarketData:
    synthetic = False

    def scenarios(self, snapshot, at):
        return {}, None, YAHOO_SOURCE

    def daily(self, symbol, *, yahoo_symbol, at=None, market=None,
              asset_type=None, deadline=None):
        return {"status": "missing", "reason": "활성화된 가격 이력 공급처 없음"}

    def research_bundles(self, positions, at, deadline=None,
                         data_keys=None, data_key_failures=()):
        warning = "공식 공시 수집이 활성화되지 않았습니다."
        return ({"sources": [], "warnings": [warning], "dossiers": {}},
                {"sources": [], "warnings": [warning]})


class SyntheticMarket(MarketData):
    synthetic = True

    @staticmethod
    def history(dates, key, currency, fx=False):
        values = [round((1400 if fx else 100 + key) * (1 + i / 300) * (1 + 0.04 * sin(i * (key + 1) / 9)), 6)
                  for i in range(len(dates))]
        return {"status": "ok", "dates": dates, "closes": values, "adjusted_closes": values if not fx else None,
                "volumes": [1000 + i for i in range(len(dates))], "source": SYNTHETIC_SOURCE,
                "currency": currency, "instrument_type": "CURRENCY" if fx else "EQUITY",
                "exchange_timezone": "UTC", "data_points": len(dates), "as_of": dates[-1]}

    def scenarios(self, snapshot, at):
        anchor = date.fromisoformat(at[:10])
        end = anchor.year * 12 + anchor.month - 2
        dates = []
        for index in range(end - 179, end + 1):
            year, month = divmod(index, 12)
            dates.append(date(year, month + 1, monthrange(year, month + 1)[1]).isoformat())
        prices = {row["symbol"]: self.history(dates, 1 + list(FIXTURES).index(row["symbol"]), row["currency"])
                  for row in snapshot["positions"]
                  if FIXTURES.get(row["symbol"]) == (row["market"], row["currency"])}
        return prices, self.history(dates, 1, "KRW", fx=True), SYNTHETIC_SOURCE

    def daily(self, symbol, *, yahoo_symbol, at=None, market=None,
              asset_type=None, deadline=None):
        if symbol not in FIXTURES or at is None:
            return super().daily(symbol, yahoo_symbol=yahoo_symbol)
        anchor = date.fromisoformat(at[:10])
        dates = [(anchor - timedelta(days=i)).isoformat() for i in range(95, 0, -1)
                 if (anchor - timedelta(days=i)).weekday() < 5]
        return self.history(dates, 2, FIXTURES[symbol][1])

    def research_bundles(self, positions, at, deadline=None,
                         data_keys=None, data_key_failures=()):
        # Synthetic fixtures never touch a data key, registered
        # or not: local mode must stay incapable of live calls.
        rows = [row for row in positions if FIXTURES.get(row["symbol"]) == (row["market"], row["currency"])]
        sources, dossiers = [], {}
        for row in rows:
            symbol = row["symbol"]
            source = evidence("합성 근거", symbol + " 합성 재무자료",
                              "https://example.test/equity/" + symbol,
                              f"{symbol} revenue=100 {row['currency']}. 가상 자료의 매출과 현금 회수를 비교합니다.",
                              at, kind="financial", symbols=[symbol])
            sources.append(source)
            dossiers[symbol] = {"symbol": symbol, "asset_type": row["asset_type"], "sector": "general",
                                "records": [], "metrics": [], "warnings": [], "source_ids": [source["id"]]}
        macro_source = evidence("합성 근거", "합성 거시 관측", "https://example.test/macro",
                                "가상의 금리 관측 자료이며 실제 데이터 아님", at, kind="indicator")
        return {"sources": sources, "warnings": [], "dossiers": dossiers}, {"sources": [macro_source], "warnings": []}


# --- Stage 3 real-data market -------------------------------------------
# Official filings (SEC/DART), FRED macro series and daily prices
# are collected through the shared cache/global spacing layer in
# hosted.public_data. Every source is default-disabled in
# settings; a disabled or failing source produces an explicit
# partial reason, never synthetic data dressed as real. FRED and
# DART prefer the job owner's own registered key (data BYOK) over
# the operator key when data BYOK is enabled. News and fund
# product documents are not connected in hosted mode yet, so deep
# reports state that gap and finish partial until they are.

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from broker import yahoo_symbol as _yahoo_symbol_for
from financials import (compute_metrics, deduplicate_records,
                        financial_evidence, financial_summaries)
from market_sessions import (LONDON_FX, NEW_YORK, SEOUL, last_completed_session,
                             session_close_epoch, truncate_incomplete)
from official_sources import DART, FUNDS, SEC, recent_records, safe_error
from price_history import (CACHE_TTL_SECONDS, DEFAULT_CHART_RANGE, FX_SYMBOL,
                           LAGGING_CACHE_TTL_SECONDS, STALE_SERIES_DAYS,
                           TOTAL_RETURN_CHART_RANGE,
                           _check_identity, _history, _missing, _recent,
                           chart_url, complete_through_for,
                           expected_exchange_timezone,
                           parse_yahoo_chart, trusted_exchange_timezone)
from price_history_sources import (BROWSER_HEADERS, NASDAQ, NASDAQ_HEADERS,
                                   NAVER_KR, NAVER_US, NAVER_US_HEADERS,
                                   _naver_us_acceptable_codes,
                                   alternate_sources, local_now, nasdaq_url,
                                   naver_kr_url, naver_us_url, parse_nasdaq,
                                   parse_naver_kr, parse_naver_us)

from collectors import fred_evidence
from official_sources import OfficialError as _OfficialError
from .public_data import (FRED_SERIES, FeedUnavailable,
                          OfficialCacheAdapter)

_CODE_REASONS = {
    "sec_disabled": "SEC 수집이 활성화되지 않음",
    "dart_disabled": "DART 키가 활성화되지 않음",
    "dart_daily_limit": "DART 일일 요청 한도 소진",
    "dart_user_key_invalid": "등록한 개인 DART 키가 거부됨(키 확인 필요)",
    "fred_disabled": "FRED 키가 활성화되지 않음",
    "fred_user_key_invalid": "등록한 개인 FRED 키가 거부됐을 수 있음(키 확인 필요)",
    "data_key_unverified_cache": "개인 키 미검증(공유 캐시 재사용)",
    "shared_cache_without_key": "키 없이 공유 캐시 공개 원본 재사용",
    "data_key_unavailable": "등록된 개인 키 복호화 불가",
    "fred_rate_limit": "FRED 요청 간격 제한",
    "fred_deadline": "작업 수집 마감으로 FRED 수집 중단",
    "sec_rate_limit": "SEC 요청 간격 제한",
    "dart_rate_limit": "DART 요청 간격 제한",
    "source_not_connected": "호스팅에 연결되지 않은 출처",
    "dart_deadline": "작업 수집 마감으로 DART 수집 중단",
    "sec_deadline": "작업 수집 마감으로 SEC 수집 중단",
}


def _explain(warnings):
    """Append a Korean explanation to known failure codes in warnings."""
    explained = []
    for warning in warnings:
        notes = [reason for code, reason in _CODE_REASONS.items()
                 if code in warning]
        if "_http_403" in warning:
            notes.append("HTTP 403 차단(클라우드 IP 차단 가능성)")
        elif "_http_" in warning:
            notes.append("공급처 HTTP 오류")
        if "_response_too_large" in warning:
            notes.append("응답 크기 상한 초과")
        if "_deadline" in warning and not any(
                "마감" in note for note in notes):
            notes.append("작업 수집 마감으로 수집 중단")
        explained.append(
            warning + (" (" + "; ".join(notes) + ")" if notes else ""))
    return explained


def _feed_reason(exc: FeedUnavailable) -> str:
    code = exc.code
    if code in _CODE_REASONS:
        return _CODE_REASONS[code]
    if code.endswith("_http_403"):
        return "HTTP 403 차단(클라우드 IP 차단 가능성)"
    if "_http_" in code:
        return "HTTP " + code.rsplit("_", 1)[-1] + " 오류"
    if code.endswith("_rate_limit"):
        return "요청 간격 제한"
    if code.endswith("_daily_limit"):
        return "일일 요청 한도 소진"
    if code.endswith("_timeout"):
        return "응답 시간 초과"
    if code.endswith("_response_too_large"):
        return "응답 크기 상한 초과"
    if code.endswith("_deadline"):
        return "작업 수집 마감으로 수집 중단"
    if code.endswith("_invalid_response"):
        return "응답 형식 오류"
    return "연결 실패"


class RealMarket(MarketData):
    """SEC/DART filings + Yahoo/Naver/Nasdaq daily prices, gated.

    ``cache`` is a SharedPublicCache; ``now_fn`` is injectable so
    completed-session policy tests can pin the clock. The same
    incomplete-session policy as the local collector applies to
    every provider: only completed sessions are adopted or cached,
    and the still-open session is named when excluded.
    """

    synthetic = False

    def __init__(self, settings, cache, *, now_fn=time.time):
        self.settings = settings
        self.cache = cache
        self.now_fn = now_fn

    # -- FRED macro -----------------------------------------------------
    def _fred_macro(self, adapter, at):
        """FRED indicator sources, or an honest partial warning.

        The effective key (the owner's own first, else the
        operator's) is resolved by the adapter. With no key at
        all the adapter is cache-only: a series another account
        already fetched is reused from the shared public cache
        (disclosed in terms section 9) and a cache miss is the
        named ``fred_disabled`` gap, never a live request and
        never synthetic macro data. A rejected user key fails
        its series as partial and is never masked by silently
        retrying on the operator key; a user key served only
        from cache is named unverified by the caller.
        """
        key, _user = adapter.effective_key("fred")
        sources, warnings = [], []
        for series_id in FRED_SERIES:
            params = {"series_id": series_id, "api_key": key or "",
                      "file_type": "json"}
            try:
                metadata = adapter.get(
                    "https://api.stlouisfed.org/fred/series",
                    provider="FRED", params=params, ttl=86400)
                observations = adapter.get(
                    "https://api.stlouisfed.org/fred/series/"
                    "observations",
                    provider="FRED",
                    params={**params, "sort_order": "desc",
                            "limit": 40},
                    ttl=3600)
                source = fred_evidence(
                    series_id, metadata["seriess"][0],
                    observations["observations"])
                sources.append(source)
                warnings.extend(source.get("warnings") or [])
            except _OfficialError as exc:
                warnings.append(
                    f"FRED {series_id}: 수집 실패 [{exc.code}]")
                if exc.code == "fred_user_key_invalid":
                    # A rejected key will reject every series;
                    # stop instead of spending nine live requests
                    # (and nine identical warnings) proving it.
                    break
            except (ValueError, KeyError, IndexError, TypeError):
                warnings.append(
                    f"FRED {series_id}: 수집 실패 "
                    "[fred_invalid_response]")
        if not key and not sources:
            # Nothing warm in cache either: one named gap with
            # the registration hint, not nine identical misses.
            hint = (" 데이터 연결 탭에서 개인 FRED 키를 등록하면 "
                    "그 키로 수집합니다."
                    if self.settings.data_byok_enabled else "")
            return {"sources": [],
                    "warnings": ["FRED 키가 활성화되지 않아 거시 "
                                 "지표를 수집하지 못했습니다 "
                                 "[fred_disabled]." + hint],
                    "collected_at": at,
                    "coverage": "FRED 거시 수집 미활성화"}
        if not key:
            warnings.append(
                "개인·운영자 FRED 키가 없어 공유 캐시에 있던 공개 "
                "원본만 재사용했습니다 [shared_cache_without_key].")
        return {"sources": sources,
                "warnings": _explain(warnings),
                "collected_at": at,
                "coverage": "FRED 공식 거시 시계열 최신 관측; "
                            "누락은 시리즈별 표시"}

    # -- official filings ---------------------------------------------
    def research_bundles(self, positions, at, deadline=None,
                         data_keys=None, data_key_failures=()):
        # Deadline-aware collection: live requests must finish by
        # ``deadline`` (the job's collection budget, leaving model/
        # render/finish reserve in analysis.execute). Cache hits
        # stay free, so a fully cached symbol still collects after
        # the deadline; live misses fail fast with a deadline code
        # and the packet is partial with the reason named.
        adapter = OfficialCacheAdapter(
            self.cache, self.settings, deadline=deadline,
            data_keys=data_keys)
        sources, warnings, dossiers = [], [], {}
        for provider in data_key_failures:
            # A registered key that cannot be decrypted is treated
            # as absent (operator path or honest partial below),
            # but the substitution is named, never silent.
            warnings.append(
                f"등록된 개인 {provider.upper()} 키를 복호화할 수 "
                "없어 그 키로 수집하지 못했습니다 "
                "[data_key_unavailable].")
        for row in positions:
            symbol = row["symbol"]
            asset_type = ("fund" if symbol in FUNDS
                          or row.get("asset_type") == "fund" else "company")
            out = {"sources": [], "records": [], "warnings": [],
                   "filings": []}
            if asset_type == "fund":
                out["warnings"].append(
                    symbol + ": ETF/펀드 공식 상품문서 수집이 호스팅에 "
                    "연결되지 않아 기업 재무비율을 적용하지 않습니다.")
            elif row["market"] in ("KOSPI", "KOSDAQ"):
                dart_key, _user = adapter.effective_key("dart")
                try:
                    # No key: cache-only reuse of an already
                    # cached public original (terms section 9);
                    # a miss surfaces as dart_disabled below.
                    out = DART(adapter, api_key=dart_key or "",
                               cache_only=not dart_key
                               ).collect(symbol, {})
                except Exception as exc:
                    out["warnings"].append(
                        symbol + " 공식자료: " + safe_error(exc))
                if not dart_key:
                    if out["records"] or out["sources"]:
                        out["warnings"].append(
                            symbol + ": 개인·운영자 DART 키가 없어 "
                            "공유 캐시에 있던 공개 원본만 "
                            "재사용했습니다 "
                            "[shared_cache_without_key].")
                    elif any("dart_disabled" in warning
                             for warning in out["warnings"]):
                        hint = (" 데이터 연결 탭에서 개인 DART 키를 "
                                "등록하면 그 키로 수집합니다."
                                if self.settings.data_byok_enabled
                                else "")
                        out["warnings"].append(
                            symbol + ": DART 운영자 키가 활성화되지 "
                            "않아 공식 공시를 수집하지 못했습니다 "
                            "[dart_disabled]." + hint)
            elif row["market"] in ("NASDAQ", "NYSE", "AMEX"):
                if not self.settings.sec_configured:
                    out["warnings"].append(
                        symbol + ": SEC 수집이 활성화되지 않아 공식 "
                        "공시를 수집하지 못했습니다 [sec_disabled].")
                else:
                    try:
                        out = SEC(
                            adapter,
                            user_agent="Equity Lens research "
                            + self.settings.sec_contact,
                        ).collect(symbol, {})
                    except Exception as exc:
                        out["warnings"].append(
                            symbol + " 공식자료: " + safe_error(exc))
            else:
                out["warnings"].append(
                    symbol + ": 공식 공시 시장 매핑 미지원")
            records, notes = deduplicate_records(out["records"])
            out["warnings"] += notes
            records = recent_records(records)
            out["sources"] += financial_evidence(
                records, symbol, out.get("cik"))
            if out.get("eps_listing_confirmed") and any(
                    record["metric"] == "basic_eps" for record in records):
                quote = self._cached_valuation_quote(row, at)
                if quote:
                    out["sources"].append(quote)
            metrics, calcs = compute_metrics(records, symbol, out["warnings"])
            out["sources"] += calcs
            out["sources"] += financial_summaries(records, symbol)
            if not records and asset_type == "company":
                out["warnings"].append(
                    symbol + ": 정규화 가능한 공식 재무값 없음; "
                    "뉴스로 재무 수치 대체 금지")
            dossier = {key: value for key, value in out.items()
                       if key not in ("sources", "records")}
            dossier.update(
                symbol=symbol, asset_type=asset_type,
                sector="fund" if asset_type == "fund" else "general",
                questions=[], records=records, metrics=metrics,
                source_ids=[source["id"] for source in out["sources"]])
            dossiers[symbol] = dossier
            sources += out["sources"]
            warnings += out["warnings"]
        if deadline is not None and self.now_fn() >= deadline:
            warnings.append(
                "작업 수집 마감에 도달해 남은 라이브 공시 수집을 "
                "중단했습니다 [collection_deadline]; 확보된 출처만으로 "
                "부분 완료합니다.")
        portfolio = {
            "sources": sources,
            "warnings": _explain(list(dict.fromkeys(warnings))),
            "dossiers": dossiers, "collected_at": at,
            "coverage": "SEC·DART 공시 재무/본문 발췌와 코드 계산; "
                        "누락은 종목별 표시",
        }
        macro = self._fred_macro(adapter, at)
        # A registered key served only from the shared cache was
        # never exercised: name it unverified so a dead key does
        # not look healthy behind warm cache hits. A key already
        # named rejected needs no second warning.
        for provider in adapter.unverified_user_keys():
            label = provider.upper()
            target = macro if provider == "fred" else portfolio
            if any(provider + "_user_key_invalid" in warning
                   for warning in target["warnings"]):
                continue
            target["warnings"] = list(dict.fromkeys(
                target["warnings"] + [
                    f"등록한 개인 {label} 키는 이번 수집에서 공유 "
                    "캐시 원본만 재사용해 검증되지 않았습니다. "
                    "키가 만료·거부 상태여도 이 보고서만으로는 "
                    "알 수 없으니 키 상태를 확인하세요 "
                    "[data_key_unverified_cache]."]))
        # News is still not connected in hosted mode: say so even
        # when FRED succeeded, so the macro stage never looks
        # complete on indicators alone.
        macro["warnings"] = list(dict.fromkeys(
            macro["warnings"] + [
                "뉴스 출처가 호스팅에 연결되지 않아 뉴스 기반 "
                "거시 맥락은 수행하지 못했습니다."]))
        return portfolio, macro

    # -- daily prices ---------------------------------------------------
    def _cached_valuation_quote(self, position, at):
        """Reuse a completed raw close without adding a live price request."""
        if not self.settings.price_configured or "yahoo" not in self.settings.price_providers:
            return None
        symbol, ticker = position["symbol"], _yahoo_symbol_for(position)
        cutoff = stamp(at)
        if cutoff is None:
            return None
        now_epoch = self.now_fn()
        candidates = []
        for chart_range in (DEFAULT_CHART_RANGE, TOTAL_RETURN_CHART_RANGE):
            bars = self._cached_series(YAHOO_SOURCE, symbol, ticker, chart_range,
                                       position["market"], now_epoch)
            if (not bars or bars.get("meta_symbol") != ticker
                    or bars.get("currency") != position["currency"]
                    or bars.get("instrument_type") != "EQUITY"):
                continue
            day = bars["dates"][-1]
            close_at = session_close_epoch(bars["exchange_timezone"], day)
            if close_at <= min(bars["fetched_at"], cutoff.timestamp()):
                candidates.append((close_at, day, bars["closes"][-1], chart_range))
        if not candidates:
            return None
        close_at, day, price, chart_range = max(candidates, key=lambda row: row[0])
        if any(row[0] == close_at and row[2] != price for row in candidates):
            return None
        return evidence(YAHOO_SOURCE, f"{symbol} 완료 일봉 종가", chart_url(ticker, chart_range),
                        {"regularMarketPrice": price, "currency": position["currency"], "listing_symbol": ticker},
                        datetime.fromtimestamp(close_at, timezone.utc).isoformat(), kind="quote", structured=True,
                        symbols=[symbol], completed_close=True, session_date=day, valuation_reference=True,
                        content_scope="공유 캐시에서 확인한 완료 일봉 일반 종가 · 정규장 마감 기준")

    def _price_key(self, provider, symbol, yahoo_symbol, chart_range):
        # FX v2 persisted already-parsed New York date labels; a
        # timezone change on read cannot recover the original day.
        # Give only this series a new namespace; keep equity cache keys.
        namespace = "price-v3-fx" if yahoo_symbol == FX_SYMBOL else "price-v2"
        identity = json.dumps(
            [namespace, provider, symbol, yahoo_symbol, chart_range],
            sort_keys=True)
        return hashlib.sha256(identity.encode()).hexdigest()

    # The completed-session bound is bound to the listing, never to
    # a reported zone on its own. The rule lives in
    # price_history.trusted_exchange_timezone, shared with the local
    # collector so hosted and local cannot drift.
    @staticmethod
    def _trusted_zone(zone, provider, yahoo_symbol, market=None):
        return trusted_exchange_timezone(zone, provider, yahoo_symbol,
                                         market)

    @staticmethod
    def _valid_series(parsed, bound):
        """Structural check for a cached/live completed-session series.

        A corrupt shared-cache row must be a miss, never an
        IndexError or a silently adopted bad bar: dates are ISO,
        strictly increasing and non-empty; closes align and are
        positive finite numbers; volumes/adjusted closes align when
        present; the last date does not pass complete_through, and
        complete_through does not pass the last completed session.
        """
        if not isinstance(parsed, dict):
            return False
        dates = parsed.get("dates")
        closes = parsed.get("closes")
        if (not isinstance(dates, list) or not isinstance(closes, list)
                or not dates or len(dates) != len(closes)
                or len(dates) > 20000):
            return False
        try:
            parsed_dates = [date.fromisoformat(day) for day in dates]
            complete = date.fromisoformat(parsed["complete_through"])
        except (KeyError, TypeError, ValueError):
            return False
        if ([day.isoformat() for day in parsed_dates] != dates
                or parsed_dates != sorted(set(parsed_dates))
                or complete.isoformat() != parsed["complete_through"]
                or parsed_dates[-1] > complete
                or complete.isoformat() > bound):
            return False

        def number(value, *, positive):
            return (isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    and (value > 0 if positive else value >= 0))

        if not all(number(value, positive=True) for value in closes):
            return False
        volumes = parsed.get("volumes")
        if volumes is not None and (
                not isinstance(volumes, list)
                or len(volumes) != len(dates)
                or not all(number(value, positive=False)
                           for value in volumes)):
            return False
        adjusted = parsed.get("adjusted_closes")
        if adjusted is not None and (
                not isinstance(adjusted, list)
                or len(adjusted) != len(dates)
                or not all(value is None
                           or number(value, positive=True)
                           for value in adjusted)):
            return False
        partial = parsed.get("partial_session_excluded")
        if partial is not None:
            try:
                if date.fromisoformat(partial).isoformat() != partial \
                        or partial <= dates[-1]:
                    return False
            except (TypeError, ValueError):
                return False
        return True

    def _cached_series(self, provider, symbol, yahoo_symbol,
                       chart_range, market, now_epoch):
        record = self.cache.read(
            self._price_key(provider, symbol, yahoo_symbol, chart_range))
        if record is None:
            return None
        fetched_at, expires_at, payload = record
        if not fetched_at <= now_epoch < expires_at:
            return None  # expired: never substituted for a live fetch
        try:
            parsed = json.loads(payload)
            if not isinstance(parsed, dict):
                return None
            if yahoo_symbol == FX_SYMBOL and (provider != YAHOO_SOURCE
                    or parsed.get("exchange_timezone") != LONDON_FX):
                return None
            zone = self._trusted_zone(
                parsed.get("exchange_timezone"), provider,
                yahoo_symbol, market)
            bound = last_completed_session(zone, now_epoch).isoformat()
            if not self._valid_series(parsed, bound):
                return None
            # Never surface a mismatched reported zone as the
            # exchange zone; the bound above already ignored it.
            parsed["exchange_timezone"] = zone
            if parsed["dates"][-1] < bound:
                # Lagging series (final bar unpublished, holiday, or
                # halt): current only as a short-lived negative cache
                # fetched after the bound session completed. A record
                # fetched before that close -- or an old record that
                # claimed complete_through=bound without the bar --
                # must refetch the final close, never serve the
                # previous session for the full TTL.
                if (fetched_at < session_close_epoch(zone, bound)
                        or now_epoch - fetched_at
                        >= LAGGING_CACHE_TTL_SECONDS):
                    return None
            today = datetime.fromtimestamp(
                now_epoch, timezone.utc).date()
            if not _recent(parsed, today, STALE_SERIES_DAYS):
                return None
            _check_identity(parsed, symbol, yahoo_symbol, market)
        except (ValueError, KeyError, TypeError, IndexError):
            return None
        # Original collection time, so _history can name the cache
        # age. Hosted has no expired-cache fallback: the expiry check
        # above already refused an expired record.
        parsed["fetched_at"] = fetched_at
        return parsed

    def _store_series(self, provider, symbol, yahoo_symbol,
                      chart_range, source_url, parsed, now_epoch=None):
        stored = {key: parsed.get(key) for key in (
            "dates", "closes", "volumes", "adjusted_closes", "currency",
            "instrument_type", "exchange_timezone", "complete_through",
            "partial_session_excluded", "meta_symbol")}
        # Lagging series get the short TTL at write time too, so the
        # shared cache itself expires them; _cached_series re-checks
        # the same bound on read for records written before this.
        ttl = CACHE_TTL_SECONDS
        if now_epoch is not None and parsed.get("dates"):
            zone = self._trusted_zone(
                parsed.get("exchange_timezone"), provider,
                yahoo_symbol)
            bound = last_completed_session(zone, now_epoch).isoformat()
            if parsed["dates"][-1] < bound:
                ttl = LAGGING_CACHE_TTL_SECONDS
        self.cache.write(
            self._price_key(provider, symbol, yahoo_symbol, chart_range),
            provider, source_url,
            json.dumps(stored, ensure_ascii=False).encode(),
            ttl)

    def _fetch_yahoo(self, symbol, yahoo_symbol, chart_range, now_epoch,
                     market=None, deadline=None):
        payload = self.cache.fetch_live(
            "yahoo", chart_url(yahoo_symbol, chart_range),
            headers={**BROWSER_HEADERS,
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=8, max_bytes=8_000_000, deadline=deadline)
        expected_zone = expected_exchange_timezone(
            YAHOO_SOURCE, yahoo_symbol, market)
        parsed = parse_yahoo_chart(payload, expected_zone=expected_zone)
        zone = self._trusted_zone(
            parsed.get("exchange_timezone"), YAHOO_SOURCE, yahoo_symbol,
            market)
        parsed["exchange_timezone"] = zone
        parsed, partial = truncate_incomplete(parsed, zone, now_epoch)
        parsed["partial_session_excluded"] = partial
        parsed["complete_through"] = complete_through_for(
            parsed["dates"],
            last_completed_session(zone, now_epoch).isoformat())
        return parsed, chart_url(yahoo_symbol, chart_range)

    def _fetch_alternate(self, provider, symbol, yahoo_symbol, market,
                         asset_type, now_epoch, deadline=None):
        if provider == NAVER_KR:
            url = naver_kr_url(yahoo_symbol)
            payload = self.cache.fetch_live(
                "naver", url, headers=BROWSER_HEADERS, raw=True,
                timeout=8, max_bytes=750_000, deadline=deadline)
            series = parse_naver_kr(payload, yahoo_symbol, now_epoch)
            zone = SEOUL
        elif provider == NAVER_US:
            codes = _naver_us_acceptable_codes(symbol, market)
            series, url = None, naver_us_url(codes[0], now_epoch)
            for code in codes:
                url = naver_us_url(code, now_epoch)
                try:
                    rows = self.cache.fetch_live(
                        "naver", url, headers=NAVER_US_HEADERS,
                        timeout=8, max_bytes=750_000, deadline=deadline)
                except FeedUnavailable as exc:
                    if exc.code in ("naver_http_400", "naver_http_404"):
                        continue
                    raise
                series = parse_naver_us(rows, codes, now_epoch)
                if series is not None:
                    break
            if series is None:
                raise ValueError(
                    "네이버 해외 일봉에 해당 종목의 유효한 종가가 없습니다.")
            zone = NEW_YORK
        else:  # NASDAQ
            today = local_now(NEW_YORK, now_epoch).date()
            classes = (("etf", "stocks") if asset_type == "fund"
                       else ("stocks", "etf"))
            series, url = None, nasdaq_url(yahoo_symbol, classes[0], today)
            for asset_class in classes:
                url = nasdaq_url(yahoo_symbol, asset_class, today)
                try:
                    reply = self.cache.fetch_live(
                        "nasdaq", url, headers=NASDAQ_HEADERS,
                        timeout=8, max_bytes=750_000, deadline=deadline)
                except FeedUnavailable as exc:
                    if exc.code in ("nasdaq_http_400",
                                    "nasdaq_http_404"):
                        continue
                    raise
                series = parse_nasdaq(reply, yahoo_symbol, now_epoch)
                if series is not None:
                    break
            if series is None:
                raise ValueError(
                    "종목이 일치하는 Nasdaq 가격 이력이 없습니다.")
            zone = NEW_YORK
        series.setdefault("adjusted_closes", None)
        series.setdefault("instrument_type", None)
        series.setdefault("exchange_timezone", zone)
        series["complete_through"] = complete_through_for(
            series["dates"],
            last_completed_session(zone, now_epoch).isoformat())
        return series, url

    def daily(self, symbol, *, yahoo_symbol, at=None, market=None,
              asset_type=None, chart_range=DEFAULT_CHART_RANGE,
              deadline=None):
        if not self.settings.price_configured:
            return _missing(
                symbol, yahoo_symbol,
                "가격 이력 공급처가 활성화되지 않았습니다 "
                "(운영자 설정 필요)", 0)
        enabled = self.settings.price_providers
        providers = []
        if "yahoo" in enabled:
            providers.append(YAHOO_SOURCE)
        if chart_range == DEFAULT_CHART_RANGE:
            for provider in alternate_sources(symbol, yahoo_symbol):
                gate = "naver" if provider in (NAVER_KR, NAVER_US) \
                    else "nasdaq"
                if gate in enabled:
                    providers.append(provider)
        if not providers:
            return _missing(
                symbol, yahoo_symbol,
                "활성화된 가격 이력 공급처가 이 종목을 지원하지 않습니다",
                0)
        now_epoch = self.now_fn()
        today = datetime.fromtimestamp(now_epoch, timezone.utc).date()
        attempts = 0
        failures = []
        for provider in providers:
            cached = self._cached_series(
                provider, symbol, yahoo_symbol, chart_range, market,
                now_epoch)
            if cached is not None:
                # A cached alternate still names why the primary
                # failed; otherwise the block disappears from the
                # report exactly when the fallback works.
                note = ("; ".join(failures)
                        + " · 대체 출처 캐시에서 수집했습니다."
                        if failures else None)
                return _history(symbol, yahoo_symbol, cached, provider,
                                attempts, chart_range, cached=True,
                                note=note, now_epoch=now_epoch)
            attempts += 1
            try:
                if provider == YAHOO_SOURCE:
                    parsed, source_url = self._fetch_yahoo(
                        symbol, yahoo_symbol, chart_range, now_epoch,
                        market=market, deadline=deadline)
                else:
                    parsed, source_url = self._fetch_alternate(
                        provider, symbol, yahoo_symbol, market,
                        asset_type, now_epoch, deadline=deadline)
                _check_identity(parsed, symbol, yahoo_symbol, market)
                zone = self._trusted_zone(
                    parsed.get("exchange_timezone"), provider,
                    yahoo_symbol, market)
                parsed["exchange_timezone"] = zone
                bound = last_completed_session(
                    zone, now_epoch).isoformat()
                if not parsed.get("dates"):
                    raise ValueError(
                        "완료된 세션의 종가가 없습니다 "
                        "(미완성 당일 봉만 있음)")
                if not self._valid_series(parsed, bound):
                    raise ValueError("가격 이력 구조 검증 실패")
                if not _recent(parsed, today, STALE_SERIES_DAYS):
                    raise ValueError(
                        f"오래된 가격 이력: 마지막 세션 "
                        f"{parsed['dates'][-1]}이(가) "
                        f"{STALE_SERIES_DAYS}일보다 오래돼 현재 "
                        "시리즈로 채택하지 않습니다.")
            except FeedUnavailable as exc:
                failures.append(f"{provider}: {_feed_reason(exc)}")
                continue
            except ValueError as exc:
                failures.append(f"{provider}: {str(exc)[:160]}")
                continue
            self._store_series(provider, symbol, yahoo_symbol,
                               chart_range, source_url, parsed,
                               now_epoch=now_epoch)
            note = ("; ".join(failures) + " · 대체 출처에서 수집했습니다."
                    if failures else None)
            return _history(symbol, yahoo_symbol, parsed, provider,
                            attempts, chart_range, note=note)
        return _missing(symbol, yahoo_symbol, " · ".join(failures),
                        attempts)

    def scenarios(self, snapshot, at):
        """Yahoo adjusted-close histories for the basic scenario.

        Only Yahoo carries verified adjusted closes, so a Yahoo
        block leaves the scenario unavailable with the reason in
        each history instead of substituting unadjusted closes.
        Fetches run in parallel; the shared gate still spaces
        request starts deployment-wide and cache hits are free.
        """
        positions = snapshot["positions"]
        if not self.settings.price_configured \
                or "yahoo" not in self.settings.price_providers:
            reason = ("가격 이력 공급처가 활성화되지 않아 수익률 "
                      "시나리오를 계산할 수 없습니다.")
            histories = {
                row["symbol"]: _missing(
                    row["symbol"], _yahoo_symbol_for(row), reason, 0)
                for row in positions}
            return histories, _missing("KRW=X", "KRW=X", reason, 0), \
                YAHOO_SOURCE

        def fetch(row):
            return row["symbol"], self.daily(
                row["symbol"], yahoo_symbol=_yahoo_symbol_for(row),
                market=row["market"], asset_type=row.get("asset_type"),
                chart_range=TOTAL_RETURN_CHART_RANGE)

        with ThreadPoolExecutor(max_workers=4) as pool:
            histories = dict(pool.map(fetch, positions))
        fx = None
        if any(row["currency"] == "USD" for row in positions):
            fx = self.daily("KRW=X", yahoo_symbol="KRW=X",
                            chart_range=TOTAL_RETURN_CHART_RANGE)
        return histories, fx, YAHOO_SOURCE


def market_for(settings, store):
    """Market implementation for an environment.

    Local is always synthetic. Staging stays synthetic unless the
    operator explicitly configured a real data source (collection
    can then be rehearsed with the mock model, no paid calls).
    Production always uses the real market; disabled sources
    report themselves missing instead of serving fixtures.
    """
    from .public_data import SharedPublicCache
    if settings.environment == "local":
        return SyntheticMarket()
    if settings.environment == "staging" and not (
            settings.sec_configured or settings.dart_configured
            or settings.fred_configured or settings.data_byok_enabled
            or settings.price_configured):
        return SyntheticMarket()
    return RealMarket(settings, SharedPublicCache(store))
