# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared CLI/worker collection and four-agent research pipeline."""
from __future__ import annotations
import copy
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as day_time, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo
from common import decimal, now, stamp, age_seconds
from broker import yahoo_symbol
from collectors import yahoo, naver_matches_position, portfolio_bundle, macro_bundle
from market_sessions import NEW_YORK, SEOUL, completed_close_is_current
from price_history import cached_completed_close
from price_history_sources import (ECB_ZONE, NAVER_KR, NAVER_US,
                                   fetch_completed_close_quote,
                                   fetch_ecb_usd_krw)
from agents import run_agents, failure, progress_wait
from diagnostics import (classify_collection_warning, informational_collection_warning,
                         issuer_failure_reason, macro_link_attempted_empty,
                         macro_link_complete, macro_link_failure_reason)
from holdings_cache import research_snapshot, research_file
from portfolio_scenarios import FX_SYMBOL, calculate_scenarios, position_history_issue, scenario_report

# Bounded collection retry: one initial attempt plus one retry. Collection
# failures are usually transient (network / upstream 429 / 503), while a
# second failure is treated as a real gap and recorded, not retried forever.
COLLECTION_ATTEMPTS = 2
# Backoff before the empty-bundle retry: an empty bundle usually means
# a rate limit or outage, and an immediate retry just hits it again
# (and can extend a provider's 429 cooldown).
COLLECTION_RETRY_BACKOFF_SECONDS = 10.0


def _position_zone(position):
    return SEOUL if position.get('market') in ('KOSPI', 'KOSDAQ') else NEW_YORK


def _close_from_evidence(source):
    record = json.loads(source['content'])
    return {'provider': source['provider'], 'url': source['url'],
            'observed_at': source.get('observed_at'),
            'session_date': source.get('session_date'),
            'price': record.get('regularMarketPrice'),
            'currency': record.get('currency'),
            'fresh': bool(source.get('fresh')),
            'fetched_at': source.get('fetched_at')}


def _apply_completed_close(position, close, notes, *, note_style, cached=False):
    """Value one position at a completed daily close; True when applied.

    ``note_style`` is 'already' when the collector already recorded
    the informational note (cached close), 'info' for a fresh live
    close, and 'partial' for an older close that keeps the report
    partial. During public refresh a current close or a verified cached
    close can replace a manual value in the report snapshot.
    """
    price = decimal(close['price'])
    at = close['observed_at']
    if (price <= 0 or close.get('currency') != position['currency']
            or stamp(at) is None or (age_seconds(at) or 0) < 0
            or not close.get('session_date')):
        raise ValueError('invalid completed close')
    previous_at, current_at = stamp(position.get('price_at')), stamp(at)
    manual_reference = (position.get('price_source') == '사용자 입력'
                        and (close.get('fresh') is True or cached))
    if previous_at is not None and current_at is not None \
            and current_at < previous_at and not manual_reference:
        notes.append(position['symbol'] + (
            ': 수기 가격 기준 시각이 확인된 완료 일봉보다 늦어 저장 가격 유지; 입력 시각이 실제 가격 관측 시각인지 확인하세요.'
            if position.get('price_source') == '사용자 입력' else
            ': 제공처 가격 기준이 저장 시각보다 과거라 갱신 실패; 저장 가격 유지.'))
        return False
    provider = (close['provider'] + ' · ' + close['session_date']
                + ' 완료 일봉 종가 참고치')
    if note_style == 'info':
        notes.append(position['symbol'] + ': 실시간 시세 대신 ' + provider
                     + ' 사용 (통화 ' + close['currency']
                     + '; 시각은 정규장 마감 기준, 실제 체결시각 미제공).')
    elif note_style == 'partial':
        notes.append(position['symbol'] + ': 실시간 시세 누락; ' + provider
                     + ' 사용 (시각은 정규장 마감 기준이며 실제 체결시각 미제공).')
    position.update(
        price=str(price), price_at=at,
        price_source=provider + ' · 저장 수량 기준',
        price_url=close['url'], price_refresh_status='completed_close',
        price_session_date=close['session_date'],
        price_session_zone=_position_zone(position),
        price_close_fetched_at=close.get('fetched_at'), price_close_cached=cached)
    return True


def _fred_usd_krw():
    """Optional BYOK channel: FRED DEXKOUS (H.10 noon buying rate).

    Only attempted when the user configured FRED_API_KEY, and only
    after Yahoo, the cached close and the keyless ECB reference have
    all failed to produce a current rate. H.10 publication lags by
    days, so it counts as current only on its bound session itself
    (``prompt_publication=False`` in the freshness rule).
    """
    key = os.environ.get('FRED_API_KEY')
    if not key:
        return None
    from collectors import fred as fred_collect
    evidence_row = fred_collect('DEXKOUS', key)[0]
    details = json.loads(evidence_row['content'])
    observation = details['observations'][0]
    day = datetime.strptime(observation['date'], '%Y-%m-%d').date()
    rate = decimal(observation['value'])
    if rate <= 0:
        raise ValueError('invalid FRED DEXKOUS value')
    at = datetime.combine(day, day_time(12, 0), ZoneInfo(NEW_YORK))
    fetched_epoch = time.time()
    return {'provider': 'FRED (DEXKOUS)',
            'url': 'https://fred.stlouisfed.org/series/DEXKOUS',
            'observed_at': at.astimezone(timezone.utc).isoformat(),
            'session_date': day.isoformat(), 'price': str(rate),
            'currency': 'KRW', 'zone': NEW_YORK, 'prompt': False,
            'fresh': completed_close_is_current(
                day, NEW_YORK, fetched_epoch, fetched_epoch,
                prompt_publication=False),
            'fetched_at': datetime.fromtimestamp(
                fetched_epoch, timezone.utc).isoformat(),
            'detail': '연준 H.10 뉴욕 정오 매입환율; 매매 체결환율 아님'}


def refresh_public_prices(snapshot, config):
    """Refresh valuation prices through diversified public channels.

    Per position the chain is Yahoo chart, Naver basic quote, the
    cached completed daily close from the price-history cache, then
    a live completed-close fetch (Naver daily, Nasdaq historical).
    A current completed close (freshest obtainable) is informational
    provenance. A recent enough cached close remains a named valuation
    reference during an outage. USD/KRW follows the same substitution order:
    Yahoo quote, cached completed close, ECB daily reference cross
    (keyless, official), then optional FRED DEXKOUS when the user
    configured a key. Original timestamps are retained on failure.
    """
    result = copy.deepcopy(snapshot)
    # Keep the bounded quote/series caches and provider circuit breakers
    # across repeated valuation calls in this process. A fresh app.py
    # process has its own in-memory state; the on-disk completed-close
    # cache is shared across report runs. The quote cache is only 300
    # seconds and re-grades the
    # original observation time on a hit; completed-close cache freshness
    # is checked against the latest completed market session.
    notes = result.setdefault('snapshot_warnings', [])
    tasks = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for p in result['positions']:
            p['price_refresh_status'] = 'failed'
            p.pop('price_close_cached', None)
            try:
                symbol = yahoo_symbol(p, config.get('yahoo_overrides'))
                tasks[pool.submit(yahoo, symbol, 0, allow_naver=naver_matches_position(p, symbol), market=p.get('market'), asset_type=p.get('asset_type'))] = (p, symbol)
            except ValueError:
                notes.append(p['symbol'] + ': 공개 시세 심볼 매핑 없음; 저장 가격 유지.')
        fx_task = pool.submit(yahoo, 'KRW=X', 0) if any(p['currency'] == 'USD' for p in result['positions']) else None
        for task, (p, symbol) in tasks.items():
            try:
                entries, quote_warnings = task.result()
                source = next((s for s in entries if s['kind'] == 'quote'), None)
                if source is not None and source.get('completed_close'):
                    close = _close_from_evidence(source)
                    if close['fresh']:
                        notes.extend(quote_warnings)
                        _apply_completed_close(p, close, notes,
                                               note_style='already', cached=True)
                        continue
                    # Older cached close: a live daily fetch may still
                    # hold the current session's close.
                    live = None
                    if naver_matches_position(p, symbol):
                        try:
                            live = fetch_completed_close_quote(
                                p['symbol'], symbol, p.get('market'),
                                p.get('asset_type'))
                        except ValueError as exc:
                            notes.append(
                                p['symbol'] + ': 대체 완료 일봉 확인 실패 ('
                                + str(exc) + '); 저장된 완료 종가 참고치를 사용합니다.')
                    if live is not None and (live.get('fresh')
                                             or live['session_date'] > close['session_date']):
                        if live.get('fresh'):
                            _apply_completed_close(p, live, notes,
                                                   note_style='info')
                        else:
                            notes.extend(quote_warnings)
                            _apply_completed_close(p, live, notes,
                                                   note_style='partial')
                    else:
                        notes.extend(quote_warnings)
                        _apply_completed_close(p, close, notes,
                                               note_style='already', cached=True)
                    continue
                delayed_quote = None
                check_cached_close = False
                if source is not None:
                    quote_time = stamp(source.get('observed_at'))
                    quote_age = age_seconds(source.get('observed_at'))
                    saved_time = stamp(p.get('price_at'))
                    if quote_time is None or quote_age is None or not 0 <= quote_age <= 900:
                        quote_warnings = [*quote_warnings, p['symbol'] + ': 공개 시세 시각이 오래됐거나 미확인; 완료 일봉 대체 조회.']
                        check_cached_close = True
                        if (quote_time is not None and quote_age is not None
                                and 900 < quote_age <= 7 * 86400
                                and (saved_time is None or quote_time >= saved_time)):
                            delayed_quote = source
                        source = None
                if source is None:
                    # Quote/basic and daily-series endpoints can fail
                    # independently. No substitution across Yahoo
                    # override listings or currency.
                    if not naver_matches_position(p, symbol):
                        notes.extend(quote_warnings)
                        notes.append(p['symbol'] + ': 공개 시세 응답 없음; 저장 가격·시각 유지.')
                        continue
                    # A delayed quote also masks the cache-only fallback inside
                    # yahoo(). Check that cache before probing another provider.
                    cached = cached_completed_close(p['symbol'], symbol, p.get('market'),
                                                   asset_type=p.get('asset_type')) if check_cached_close else None
                    close = cached
                    if close is None or not close['fresh']:
                        try:
                            live = fetch_completed_close_quote(p['symbol'], symbol, p.get('market'),
                                                               p.get('asset_type'))
                        except ValueError as exc:
                            if close is None and delayed_quote is None:
                                notes.extend(quote_warnings)
                                notes.append(p['symbol'] + ': 공개 시세 응답 없음; 대체 완료 일봉도 확인 실패 (' +
                                             str(exc) + '); 저장 가격·시각 유지.')
                                continue
                            quote_warnings.append(p['symbol'] + ': 대체 완료 일봉 확인 실패 (' + str(exc) + ').')
                        else:
                            if close is None or live['session_date'] >= close['session_date']:
                                close = live
                    if close is not None and close.get('fresh'):
                        _apply_completed_close(p, close, notes, note_style='info', cached=close is cached)
                        continue
                    if close is not None and (delayed_quote is None
                            or stamp(close['observed_at']) >= stamp(delayed_quote['observed_at'])):
                        notes.extend(quote_warnings)
                        _apply_completed_close(p, close, notes, note_style='partial', cached=close is cached)
                        continue
                    source = delayed_quote
                    if source is None:
                        continue
                    notes.extend(quote_warnings)
                record = json.loads(source['content'])
                at = source.get('observed_at')
                price = decimal(record['regularMarketPrice'])
                if (price <= 0 or record.get('currency') != p['currency'] or stamp(at) is None or
                        (age_seconds(at) or 0) < 0):
                    raise ValueError('invalid price/currency/time')
                previous_at, current_at = stamp(p.get('price_at')), stamp(at)
                if previous_at is not None and current_at is not None and current_at < previous_at:
                    # An explicitly entered timestamp is not market
                    # verification. Favor an independently verified
                    # recent quote over a later manual value.
                    recent_public = (p.get('price_source') == '사용자 입력'
                                     and 0 <= (age_seconds(at) or 0) <= 900)
                    if not recent_public:
                        notes.append(p['symbol'] + (
                            ': 수기 가격 기준 시각이 공개 시세보다 늦어 저장 가격 유지; 입력 시각이 실제 가격 관측 시각인지 확인하세요.'
                            if p.get('price_source') == '사용자 입력' else
                            ': 제공처 가격 기준이 저장 시각보다 과거라 갱신 실패; 저장 가격 유지.'))
                        continue
                provider = source['provider'] if source['provider'] in (NAVER_KR, NAVER_US) else 'Yahoo Finance'
                if provider in (NAVER_KR, NAVER_US):
                    notes.extend(quote_warnings)
                p.update(price=str(price), price_at=at, price_source=provider + ' · 저장 수량 기준',
                         price_url=source['url'], price_refresh_status='quote')
                for field in ('price_session_date', 'price_session_zone',
                              'price_close_fetched_at'):
                    p.pop(field, None)
            except Exception as exc:
                notes.append(p['symbol'] + ': 공개 시세 갱신 실패 (' + type(exc).__name__ + '); 저장 가격·시각 유지.')
        if fx_task:
            result['fx_refresh_status'] = 'failed'
            try:
                entries, quote_warnings = fx_task.result()
                source = next((s for s in entries if s['kind'] == 'quote'), None)
                candidates = []
                applied_quote = False
                if source is not None and source.get('completed_close'):
                    close = _close_from_evidence(source)
                    close.update(zone='Europe/London', prompt=True,
                                 detail='Yahoo USD/KRW 완료 일봉 종가; 매매 체결환율 아님')
                    candidates.append(close)
                    source = None
                if source is not None:
                    record = json.loads(source['content'])
                    rate, at = decimal(record['regularMarketPrice']), source.get('observed_at')
                    current_at = stamp(at)
                    if (rate <= 0 or record.get('currency') != 'KRW' or current_at is None
                            or not 0 <= (age_seconds(at) or 0) <= 7 * 86400):
                        raise ValueError('invalid FX quote')
                    old_at = stamp((result.get('fx') or {}).get('validFrom'))
                    if old_at and current_at < old_at:
                        recent_public = ((result.get('fx') or {}).get('source') == '사용자 입력'
                                         and 0 <= (age_seconds(at) or 0) <= 3600)
                        if not recent_public:
                            raise ValueError('older FX quote')
                    result['fx'] = {'midRate': str(rate), 'validFrom': at,
                                    'validUntil': (current_at + timedelta(hours=1)).isoformat(),
                                    'source': 'Yahoo Finance USD/KRW; 매매 체결환율 아님'}
                    result['fx_refresh_status'] = 'quote'
                    applied_quote = True
                if not applied_quote:
                    channel_notes = []
                    if not any(c['fresh'] for c in candidates):
                        try:
                            ecb = fetch_ecb_usd_krw()
                            ecb.update(zone=ECB_ZONE, prompt=True)
                            candidates.append(ecb)
                        except Exception as exc:
                            channel_notes.append('ECB 기준환율 조회 실패 ('
                                         + type(exc).__name__ + ').')
                    if not any(c['fresh'] for c in candidates):
                        try:
                            fred_row = _fred_usd_krw()
                        except Exception as exc:
                            fred_row = None
                            channel_notes.append('FRED DEXKOUS 환율 조회 실패 ('
                                         + type(exc).__name__ + ').')
                        if fred_row is not None:
                            candidates.append(fred_row)
                    if not candidates:
                        notes.extend(channel_notes)
                        notes.extend(quote_warnings)
                        raise ValueError('no FX quote or completed reference')
                    close = max(candidates,
                                key=lambda c: (bool(c['fresh']),
                                               c['session_date']))
                    rate, at = decimal(close['price']), close['observed_at']
                    current_at = stamp(at)
                    if rate <= 0 or close.get('currency') != 'KRW' \
                            or current_at is None \
                            or (age_seconds(at) or 0) < -300:
                        raise ValueError('invalid completed FX reference')
                    old_at = stamp((result.get('fx') or {}).get('validFrom'))
                    if old_at and current_at < old_at \
                            and (result.get('fx') or {}).get('source') == '사용자 입력':
                        notes.extend(quote_warnings)
                        raise ValueError('older FX reference than manual rate')
                    result['fx'] = {
                        'midRate': str(rate), 'validFrom': at,
                        'validUntil': at,
                        'source': (close['provider'] + ' · '
                                   + close['session_date']
                                   + ' 기준환율 참고치; '
                                   + close.get('detail', '매매 체결환율 아님')),
                        'session_date': close['session_date'],
                        'session_zone': close.get('zone'),
                        'close_fetched_at': close.get('fetched_at'),
                        'prompt_publication': close.get('prompt', True)}
                    result['fx_refresh_status'] = 'completed_close'
                    if close['fresh']:
                        # The cached-close path already recorded its
                        # informational note in quote_warnings.
                        if close['provider'] == 'Yahoo Finance':
                            notes.extend(quote_warnings)
                        else:
                            notes.append(
                                'USD/KRW: 실시간 환율 대신 ' + close['provider']
                                + ' · ' + close['session_date']
                                + ' 기준환율 사용 (통화 KRW; '
                                + close.get('detail', '매매 체결환율 아님')
                                + ').')
                    else:
                        notes.extend(channel_notes)
                        notes.extend(quote_warnings)
                        notes.append(
                            'USD/KRW: 실시간 환율 누락으로 ' + close['provider']
                            + ' · ' + close['session_date']
                            + ' 기준환율 참고치 사용 (최신 기준일보다 오래된 환율입니다).')
            except Exception as exc:
                cause = str(exc).strip() if isinstance(exc, ValueError) else type(exc).__name__
                if cause == 'older FX reference than manual rate' or cause == 'older FX quote':
                    cause = '수기 환율 기준 시각이 공개 기준환율보다 늦음; 입력 시각 확인 필요'
                notes.append('공개 USD/KRW 갱신 실패 (' + cause[:160] + '); 저장 환율 참고치 사용.')
    result['snapshot_warnings'] = list(dict.fromkeys(notes))
    return result


class ResearchPortfolio:
    """No Toss constructor, token, account lookup or credential requirement."""
    def __init__(self, output, config, *, path=None, refresh=True):
        self.path = research_file(output, path)
        self.config, self.refresh = config, refresh
    def snapshot(self):
        print('[시작] 저장 포트폴리오 파일 읽기', flush=True)
        result = research_snapshot(self.path)
        print(f'[완료] 저장 포트폴리오 · {len(result["positions"])}종목', flush=True)
        if self.refresh:
            with progress_wait('공개 시세·환율 조회'):
                return refresh_public_prices(result, self.config)
        result['snapshot_warnings'].append('시세·환율 갱신을 생략했습니다. 저장된 관측값을 사용합니다.')
        return result


def safe_bundle(collector, *args):
    try:
        bundle = collector(*args)
        if not isinstance(bundle, dict) or not isinstance(bundle.get('sources'), list):
            raise ValueError('invalid collection bundle')
        return bundle
    except Exception as exc:
        return {'sources': [], 'warnings': ['수집 단계 실패 (' + type(exc).__name__ + '); 해당 범위가 누락되었습니다.'],
                'coverage': '수집 실패', 'collected_at': now()}


def _bundle_is_empty(bundle):
    """A bundle counts as failed collection when it carries no sources at all.

    A bundle with sources but warnings is partial collection, not a failure:
    retrying it would only re-fetch the same partial set.
    """
    return not isinstance(bundle, dict) or not bundle.get('sources')


def _collect_with_retry(collector, *args, attempts=COLLECTION_ATTEMPTS, sleep=None,
                        backoff_seconds=COLLECTION_RETRY_BACKOFF_SECONDS):
    """Run a collection bundle, retrying once on empty/exceptional results.

    Bounded: at most ``attempts`` tries (default 2). The returned bundle
    always carries ``collection_attempts`` and, on failure, a short
    ``collection_error`` so diagnostics can tell a transient failure from a
    genuine data gap. A retry never discards a previous partial result: if
    the retry is also empty, the fuller of the two bundles is kept.
    """
    last_error = ''
    best = None
    for attempt in range(1, max(1, attempts) + 1):
        bundle = safe_bundle(collector, *args)
        bundle = copy.deepcopy(bundle)
        bundle['collection_attempts'] = attempt
        if not _bundle_is_empty(bundle):
            if attempt > 1:
                bundle.setdefault('warnings', []).append(
                    f'수집 {attempt}회 시도 만에 자료 확보; 이전 시도는 빈 결과였습니다.')
            return bundle
        # Keep the attempt with the most explanatory warnings.
        if best is None or len(bundle.get('warnings', [])) > len(best.get('warnings', [])):
            best = bundle
        warnings = bundle.get('warnings', [])
        last_error = warnings[-1] if warnings else 'empty bundle'
        if attempt < max(1, attempts):
            # collector may be a callable object / Mock without __name__
            # (e.g. the Stub collectors in test_transfer.py); never let the
            # retry log itself crash the collection.
            collector_name = getattr(collector, "__name__", None) or type(collector).__name__
            print(f'[수집 재시도] {collector_name} · {attempt}/{max(1, attempts)} · 빈 결과; '
                  f'{backoff_seconds:g}초 백오프 후 1회 더 시도합니다.', flush=True)
            (sleep or time.sleep)(backoff_seconds * attempt)
    assert best is not None
    best['collection_attempts'] = max(1, attempts)
    best['collection_error'] = last_error
    best.setdefault('warnings', []).append(
        f'수집 {max(1, attempts)}회 시도에도 자료 없음 ({last_error}); 해당 범위가 누락되었습니다.')
    return best


def cap_sources(bundle, limit):
    result = copy.deepcopy(bundle)
    sources = result.get('sources', [])
    if len(sources) > limit:
        result['sources'] = sources[:limit]
        result.setdefault('warnings', []).append(f'출처 예산으로 {len(sources) - limit}개 자료를 생략했습니다. 분석 범위가 제한됩니다.')
    return result


def _stage_status(stage):
    """Normalise one legacy ``{'status': 'ok'|'failed', ...}`` stage.

    The reason is the stage's own recorded failure cause (``reason`` /
    ``failure_code``), never ``limitations[0]``: limitations start with
    collection context such as the holdings date, which is not a cause.
    """
    if not isinstance(stage, dict):
        return {'status': 'failed', 'reason': 'stage missing'}
    if stage.get('section_status') == 'partial' and stage.get('status') == 'ok':
        return {'status': 'partial',
                'reason': str(stage.get('reason') or '일부 항목만 검토 통과')}
    if stage.get('status') == 'ok':
        return {'status': 'completed'}
    reason = stage.get('reason')
    if not reason and stage.get('failure_code'):
        reason = '단계 실패 [' + str(stage['failure_code']) + ']'
    if not reason:
        # Legacy stages without a recorded cause: prefer a limitation that
        # actually describes a failure over leading context notes.
        limitations = (stage.get('report') or {}).get('limitations') or []
        reason = next((note for note in limitations if isinstance(note, str) and any(
            marker in note for marker in ('실패', '통과한 주장이 없어', '완료하지 못', '보류', '출처가 없습니다'))),
            'stage failed')
    return {'status': 'failed', 'reason': str(reason)}


def _company_status(company):
    """Per-ticker status, including unmet coverage topics as missing items."""
    symbol = company.get('symbol', '')
    status = company.get('status')
    macro_status = company.get('macro_status')
    unmet = [row.get('label', row.get('topic', '')) for row in company.get('coverage', [])
             if row.get('status') != '검토 통과']
    entry = {'symbol': symbol,
             'status': 'completed' if status == 'ok' else 'failed',
             # Attempted-empty (EMPTY_SYNTHESIS) is a finished link
             # stage; never-attempted/usage-limited/review-failed is not.
             'macro_status': 'completed' if macro_link_complete(company) else 'failed',
             'macro_link_outcome': ('linked' if macro_status == 'ok'
                                    else 'no_link' if macro_link_attempted_empty(company)
                                    else 'failed'),
             'insights': len(company.get('insights', [])),
             'macro_links': len(company.get('macro_links', [])),
             'unmet_topics': unmet}
    reasons = []
    if status != 'ok':
        reasons.append('기업 분석 실패: ' + issuer_failure_reason(company))
    if not macro_link_complete(company):
        reasons.append('거시 연결 실패: ' + macro_link_failure_reason(company.get('macro_warnings')))
    if reasons:
        entry['reason'] = '; '.join(reasons)
    return entry


def build_section_status(result, portfolio=None, macro=None, *, expected_symbols=()):
    """Per-section status plus a flat missing-item list for one run result.

    Sections: ``collection`` (portfolio/macro bundles), ``macro``,
    ``companies`` (per ticker, incl. macro linkage), ``synthesis``,
    ``technical_analysis``. A section is ``completed`` only when its own
    output is present and accepted; ``partial`` means some but not all of
    its items completed; ``failed`` means none did. Collection with
    sources but gap warnings is ``partial``, not ``completed``: one
    surviving source does not make collection complete.
    ``record_section_status`` folds these sections into ``complete``.
    """
    sections = {}
    missing = []
    checklist = []
    company_collection_reason = None

    for name, bundle in (('portfolio', portfolio), ('macro', macro)):
        if bundle is None:
            continue
        count = len(bundle.get('sources', []))
        attempts = bundle.get('collection_attempts', 1)
        # Gap judgement matches diagnostics: informational notes and
        # channel failures offset by a substitute channel success
        # evidenced in this bundle's sources are not gaps and never
        # enter partial_reasons (the warning text stays on record in
        # the section's warnings); every other bundle warning is a
        # gap (fail-closed for unrecognised wording, and for
        # all-channel failures with no substitute source).
        deep_for_symbols = result.get('research_v2') \
            if isinstance(result.get('research_v2'), dict) else {}
        bundle_symbols = [c.get('symbol') for c in deep_for_symbols.get('companies', [])
                          if isinstance(c, dict) and c.get('symbol')]
        bundle_symbols += list((bundle.get('dossiers') or {}).keys())
        bundle_symbols += [s for source in bundle.get('sources', [])
                           if isinstance(source, dict)
                           for s in (source.get('symbols') or [])]
        gap_warnings = [warning for warning in bundle.get('warnings', [])
                        if isinstance(warning, str)
                        and not informational_collection_warning(
                            warning, bundle_symbols if name == 'portfolio' else (),
                            scope=name, sources=bundle.get('sources', []))]
        entry = {'status': ('failed' if not count else
                            'partial' if gap_warnings or bundle.get('collection_error')
                            else 'completed'),
                 'sources': count, 'attempts': attempts}
        if bundle.get('collection_error'):
            entry['reason'] = str(bundle['collection_error'])
        elif count == 0:
            # Name the specific collection gap (e.g. a disconnected
            # feed) instead of a generic empty-collection label, so
            # partial_reasons says why nothing was collected.
            entry['reason'] = gap_warnings[0] if gap_warnings \
                else '수집된 출처 없음'
        elif gap_warnings:
            entry['reason'] = gap_warnings[0]
        if bundle.get('warnings'):
            entry['warnings'] = list(bundle['warnings'])
        sections['collection_' + name] = entry
        if name == 'portfolio' and entry['status'] != 'completed':
            if not count or bundle.get('collection_error'):
                company_collection_reason = entry['reason']
            else:
                valuation_warnings = set(bundle.get('valuation_warnings') or [])
                company_collection_reason = next(
                    (warning for warning in gap_warnings if warning not in valuation_warnings), None)
        if count == 0 or bundle.get('collection_error'):
            missing.append({'section': 'collection_' + name,
                            'reason': entry.get('reason', '수집된 출처 없음')})
        if count:
            for warning in gap_warnings:
                missing.append({'section': 'collection_' + name, 'reason': warning})

    macro_stage = _stage_status(result.get('macro'))
    collection_macro = sections.get('collection_macro')
    if macro_stage['status'] == 'completed' and collection_macro \
            and collection_macro['status'] != 'completed':
        macro_stage = {'status': 'partial',
                       'reason': '거시 수집이 부분 완료: ' + str(collection_macro.get('reason', '수집 경고'))}
    sections['macro'] = macro_stage
    if macro_stage['status'] in ('failed', 'partial'):
        # A partial macro stage must also reach missing_items (and thus
        # partial_reasons): otherwise the report is partial with an empty
        # headline reason. Skip only when a collection warning already
        # recorded above carries the same cause.
        reason = macro_stage.get('reason', 'macro stage failed')
        if not any(item['reason'] in reason or reason in item['reason']
                   for item in missing):
            missing.append({'section': 'macro', 'reason': reason})

    companies = []
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    if deep is not None:
        for company in deep.get('companies', []):
            entry = _company_status(company)
            companies.append(entry)
            if entry['status'] != 'completed':
                missing.append({'section': 'company', 'symbol': entry['symbol'],
                                'reason': entry.get('reason', 'company analysis failed')})
            if entry['macro_status'] != 'completed':
                missing.append({'section': 'macro_link', 'symbol': entry['symbol'],
                                'reason': entry.get('reason', 'macro linkage failed')})
            if entry.get('macro_link_outcome') == 'no_link':
                checklist.append({'section': 'macro_link', 'symbol': entry['symbol'],
                                  'reason': '거시 연결 시도 완료·연결 근거 없음'})
            for topic in entry['unmet_topics']:
                # Coverage stays in missing_items for compatibility
                # and is mirrored to the non-blocking checklist.
                missing.append({'section': 'coverage', 'symbol': entry['symbol'],
                                'reason': '미충족 주제: ' + topic})
                checklist.append({'section': 'coverage', 'symbol': entry['symbol'],
                                  'reason': '미충족 주제: ' + topic})
    if companies:
        companies_status = ('completed' if all(c['status'] == 'completed' for c in companies)
                            else 'partial' if any(c['status'] == 'completed' for c in companies)
                            else 'failed')
    else:
        # Legacy (non-deep) runs have no per-company rows; the portfolio
        # stage itself is the company section.
        companies_status = _stage_status(result.get('portfolio'))['status']
    companies_entry = {'status': companies_status, 'companies': companies}
    if companies_status == 'completed' and company_collection_reason:
        companies_entry = {'status': 'partial', 'companies': companies,
                           'reason': '기업 자료 수집이 부분 완료: ' + company_collection_reason}
    sections['companies'] = companies_entry

    synthesis = _stage_status(result.get('synthesis'))
    if companies:
        linked = sum(company['macro_status'] == 'completed' for company in companies)
        synthesis['status'] = ('completed' if linked == len(companies)
                               else 'partial' if linked else 'failed')
        if synthesis['status'] == 'partial':
            synthesis['reason'] = f'기업·거시 연결 {linked}/{len(companies)}개 종목만 검토 통과'
    sections['synthesis'] = synthesis
    if synthesis['status'] == 'failed':
        missing.append({'section': 'synthesis', 'reason': synthesis.get('reason', 'synthesis stage failed')})

    # Coverage is measured against the requested holdings / company
    # set, not just the keys that happen to survive in a result map.
    expected = {s for s in expected_symbols if isinstance(s, str) and s}
    expected.update(c['symbol'] for c in companies if isinstance(c.get('symbol'), str) and c['symbol'])
    technical = result.get('technical_analysis')
    price_status = result.get('price_history_status')
    if isinstance(technical, dict):
        expected.update(technical)
    if isinstance(price_status, dict):
        expected.update(price_status)
    if isinstance(technical, dict):
        done = sorted(s for s, v in technical.items()
                      if isinstance(v, dict) and v.get('status') == 'ok')
        missing_symbols = sorted(expected - set(done))
        sections['technical_analysis'] = {
            'status': 'completed' if done and not missing_symbols else 'partial' if done else 'failed',
            'completed_symbols': done, 'missing_symbols': missing_symbols}
        for symbol in missing_symbols:
            entry = technical.get(symbol)
            reason = entry.get('reason') if isinstance(entry, dict) else None
            missing.append({'section': 'technical_analysis', 'symbol': symbol,
                            'reason': reason or '계산에 필요한 가격 이력 부족'})
    else:
        sections['technical_analysis'] = {'status': 'failed',
                                          'reason': '기술적 분석이 아직 실행되지 않았습니다.'}
        missing.append({'section': 'technical_analysis',
                        'reason': '기술적 분석이 아직 실행되지 않았습니다.'})

    # An explicitly present map (including empty) or a current run
    # that supplied trusted holdings must account for every symbol.
    # Older saved reports may have no price_history_status field at all.
    if isinstance(price_status, dict) or expected_symbols:
        price_status = price_status if isinstance(price_status, dict) else {}
        done = sorted(s for s, v in price_status.items()
                      if isinstance(v, dict) and v.get('status') == 'ok')
        failed = sorted(expected - set(done))
        sections['price_history'] = {
            'status': 'completed' if done and not failed else 'failed' if not done else 'partial',
            'completed_symbols': done, 'missing_symbols': failed}
        for symbol in failed:
            entry = price_status.get(symbol)
            reason = entry.get('reason') if isinstance(entry, dict) else None
            missing.append({'section': 'price_history', 'symbol': symbol,
                            'reason': str(reason or ('가격 이력 수집 진행 중' if result.get('preliminary')
                                                     else '가격 이력 결과 미확인'))})

    return {'sections': sections, 'missing_items': missing,
            'checklist_items': checklist}


def _price_history_for(symbol, snapshot, sources):
    """Return ``(closes, volumes, dates)`` for a ticker, or ``None``.

    Sources, in order: an explicit ``snapshot['price_history'][symbol]``
    mapping, then a collected ``kind == 'price_history'`` source whose
    JSON content carries ``closes``/``volumes``/``dates`` lists. If neither
    carries a series, the technical agent invokes the price-history collector.
    """
    history = (snapshot or {}).get('price_history') or {}
    entry = history.get(symbol) if isinstance(history, dict) else None
    if isinstance(entry, dict):
        closes, volumes, dates = entry.get('closes'), entry.get('volumes'), entry.get('dates')
        if isinstance(closes, list) and closes and isinstance(dates, list) and len(dates) == len(closes):
            volumes = volumes if isinstance(volumes, list) and len(volumes) == len(closes) else None
            return closes, volumes, dates
    for source in sources or []:
        if source.get('kind') != 'price_history':
            continue
        symbols = source.get('symbols') or []
        if symbol not in symbols:
            continue
        try:
            payload = json.loads(source.get('content') or '')
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        closes, volumes, dates = payload.get('closes'), payload.get('volumes'), payload.get('dates')
        if isinstance(closes, list) and closes and isinstance(dates, list) and len(dates) == len(closes):
            volumes = volumes if isinstance(volumes, list) and len(volumes) == len(closes) else None
            return closes, volumes, dates
    return None


def _yahoo_symbol_for(symbol, snapshot, config=None):
    """Map a portfolio symbol to its Yahoo symbol (``005930`` -> ``005930.KS``).

    Falls back to the raw symbol when there is no matching position or no
    mapping exists, so the price-history collector still gets a chance.
    """
    for p in (snapshot or {}).get('positions', []) or []:
        if p.get('symbol') != symbol:
            continue
        try:
            overrides = (config or {}).get('yahoo_overrides') if isinstance(config, dict) else None
            return yahoo_symbol(p, overrides)
        except (ValueError, KeyError, TypeError):
            return symbol
    return symbol


def _price_history_status_entry(history):
    """Summary of one :func:`price_history.get_price_history` result (no series)."""
    entry = {'status': history.get('status', 'missing'),
             'symbol': history.get('symbol'),
             'yahoo_symbol': history.get('yahoo_symbol'),
             'data_points': history.get('data_points', 0),
             'as_of': history.get('as_of'),
             'cached': bool(history.get('cached')),
             'attempts': history.get('attempts', 0)}
    if history.get('reason'):
        entry['reason'] = str(history['reason'])
    if history.get('source'):
        entry['source'] = str(history['source'])
    if history.get('partial_session_excluded'):
        entry['partial_session_excluded'] = str(history['partial_session_excluded'])
    if history.get('complete_through'):
        entry['complete_through'] = str(history['complete_through'])
    if history.get('currency'):
        entry['currency'] = str(history['currency'])
    if history.get('price_basis'):
        entry['price_basis'] = str(history['price_basis'])
    if isinstance(history.get('cache_age_seconds'), (int, float)):
        entry['cache_age_seconds'] = history['cache_age_seconds']
    if history.get('cache_fetched_at'):
        entry['cache_fetched_at'] = str(history['cache_fetched_at'])
    if isinstance(history.get('warnings'), list) and history['warnings']:
        entry['warnings'] = [str(w) for w in history['warnings']]
    return entry


def run_technical_agent(snapshot, sources, config=None, price_history_fn=None, *,
                        dossiers=None, extra_symbols=()):
    """Run the fourth agent from daily closes and volume, independently of the model."""
    technical = {}
    price_history_status = {}
    positions = {row['symbol']: row for row in (snapshot or {}).get('positions', []) if row.get('symbol')}
    symbols = dict.fromkeys([*positions, *extra_symbols])
    dossiers = dossiers or {}
    try:
        from technical_analysis import analyze_technical
    except ImportError as exc:
        reason = 'technical_analysis module unavailable (' + type(exc).__name__ + ')'
        for symbol in symbols:
            technical[symbol] = {'status': 'missing', 'reason': reason}
            price_history_status[symbol] = {'status': 'missing', 'symbol': symbol,
                                            'yahoo_symbol': _yahoo_symbol_for(symbol, snapshot, config),
                                            'data_points': 0, 'as_of': None, 'cached': False,
                                            'attempts': 0,
                                            'reason': '기술적 분석 모듈 없음; 가격 이력 조회 생략'}
        return {'technical_analysis': technical, 'price_history_status': price_history_status}
    if price_history_fn is None:
        try:
            from price_history import get_price_history as _collector
        except ImportError as exc:
            reason = 'price_history module unavailable (' + type(exc).__name__ + ')'
            for symbol in symbols:
                technical[symbol] = {'status': 'missing', 'reason': 'no price history'}
                price_history_status[symbol] = {'status': 'missing', 'symbol': symbol,
                                                'yahoo_symbol': _yahoo_symbol_for(symbol, snapshot, config),
                                                'data_points': 0, 'as_of': None, 'cached': False,
                                                'attempts': 0, 'reason': reason}
            return {'technical_analysis': technical, 'price_history_status': price_history_status}

        def price_history_fn(symbol, *, yahoo_symbol):
            position = positions.get(symbol, {})
            asset_type = dossiers.get(symbol, {}).get('asset_type') or position.get('asset_type')
            return _collector(symbol, yahoo_symbol=yahoo_symbol, asset_type=asset_type, market=position.get('market'))
    for symbol in symbols:
        yahoo_sym = _yahoo_symbol_for(symbol, snapshot, config)
        history = _price_history_for(symbol, snapshot, sources)
        if history is not None:
            closes, volumes, dates = history
            price_history_status[symbol] = {'status': 'ok', 'symbol': symbol,
                                            'yahoo_symbol': yahoo_sym,
                                            'data_points': len(closes),
                                            'as_of': dates[-1] if dates else None,
                                            'cached': False, 'attempts': 0,
                                            'currency': positions.get(symbol, {}).get('currency'),
                                            'price_basis': '종가(조정 여부 미확인)',
                                            'source': 'snapshot/source price_history'}
            collected = {}
        else:
            try:
                collected = price_history_fn(symbol, yahoo_symbol=yahoo_sym)
            except Exception as exc:
                collected = {'status': 'missing', 'symbol': symbol, 'yahoo_symbol': yahoo_sym,
                             'reason': type(exc).__name__ + ': ' + str(exc)[:120],
                             'data_points': 0, 'as_of': None, 'cached': False, 'attempts': 0}
            if not isinstance(collected, dict):
                collected = {'status': 'missing', 'symbol': symbol, 'yahoo_symbol': yahoo_sym,
                             'reason': 'price_history collector returned invalid result',
                             'data_points': 0, 'as_of': None, 'cached': False, 'attempts': 0}
            price_history_status[symbol] = _price_history_status_entry(collected)
            if collected.get('status') != 'ok':
                technical[symbol] = {'status': 'missing', 'reason': collected.get('reason') or '가격 이력 없음'}
                continue
            closes = collected.get('closes') or []
            volumes = collected.get('volumes')
            dates = collected.get('dates') or []
            if not isinstance(closes, list) or not closes:
                reason = '가격 이력 응답에 유효한 종가가 없습니다.'
                technical[symbol] = {'status': 'missing', 'reason': reason}
                price_history_status[symbol].update(status='missing', data_points=0, as_of=None, reason=reason)
                continue
            if not isinstance(volumes, list) or len(volumes) != len(closes):
                volumes = None
            if not isinstance(dates, list) or len(dates) != len(closes):
                dates = None
            history = (closes, volumes, dates)
        closes, volumes, dates = history
        try:
            technical[symbol] = analyze_technical(
                symbol, closes, volumes, dates,
                price_basis=price_history_status[symbol].get('price_basis'),
                currency=(price_history_status[symbol].get('currency')
                          or positions.get(symbol, {}).get('currency')),
                adjusted_closes=collected.get('adjusted_closes') if isinstance(collected, dict) else None)
        except Exception as exc:
            technical[symbol] = {'status': 'missing',
                                 'reason': type(exc).__name__ + ': ' + str(exc)[:120]}
        excluded = price_history_status[symbol].get('partial_session_excluded')
        if excluded and isinstance(technical[symbol].get('warnings'), list):
            technical[symbol]['warnings'].append(
                f'미완성 당일 세션({excluded})의 부분봉은 종가로 채택하지 않아 지표에서 제외했습니다.')
        # The status entry must name the basis the indicators were
        # actually calculated on (complete adjusted closes switch it),
        # not only the collector's raw-series label.
        if technical[symbol].get('price_basis'):
            price_history_status[symbol]['price_basis'] = str(
                technical[symbol]['price_basis'])
        for warning in price_history_status[symbol].get('warnings') or []:
            if isinstance(technical[symbol].get('warnings'), list) \
                    and warning not in technical[symbol]['warnings']:
                technical[symbol]['warnings'].append(warning)
    return {'technical_analysis': technical, 'price_history_status': price_history_status}


def attach_technical_analysis(result, snapshot, sources, config=None, price_history_fn=None):
    """Attach technical results when rebuilding an existing report."""
    deep = result.get('research_v2')
    extra_symbols = [row['symbol'] for row in deep.get('companies', []) if row.get('symbol')] if isinstance(deep, dict) else ()
    result.update(run_technical_agent(snapshot, sources, config, price_history_fn, extra_symbols=extra_symbols))
    return result['technical_analysis']


def _scenario_placeholder(snapshot, config, report_as_of):
    options = config.get('portfolio_scenarios', {})
    if not isinstance(options, dict) or not isinstance(options.get('enabled', True), bool):
        return scenario_report(snapshot, report_as_of, reason='시나리오 설정의 enabled 값을 확인하세요.')
    if not options.get('enabled', True):
        return scenario_report(snapshot, report_as_of, status='disabled', reason='설정에서 시나리오를 껐습니다.')
    return scenario_report(snapshot, report_as_of, status='pending', reason='가격·환율 자료 확인 중입니다.')


def _run_price_sections(snapshot, sources, config, scenario, dossiers):
    if scenario['status'] != 'pending':
        return {**run_technical_agent(snapshot, sources, config, dossiers=dossiers),
                'portfolio_scenarios': scenario}

    from price_history import (TOTAL_RETURN_CHART_RANGE, YAHOO_SOURCE, get_price_history,
                               import_rolling_history, technical_price_window)

    positions = {p['symbol']: p for p in snapshot.get('positions', [])}
    eligible, blocked = {}, {}
    for symbol, position in positions.items():
        if position_history_issue(position):
            continue
        ticker = _yahoo_symbol_for(symbol, snapshot, config)
        if ticker != yahoo_symbol(position):
            blocked[symbol] = {'status': 'missing', 'yahoo_symbol': ticker,
                               'reason': '설정된 Yahoo 심볼이 보유 종목과 동일한 상품인지 검증할 수 없습니다.'}
        else:
            eligible[symbol] = ticker
    extended = {}
    dossiers = dossiers or {}

    def price_options(symbol):
        position = positions[symbol]
        return {'asset_type': dossiers.get(symbol, {}).get('asset_type') or position.get('asset_type'),
                'market': position.get('market')}

    def long_history(symbol, yahoo_sym):
        if yahoo_sym not in extended:
            try:
                history = get_price_history(
                    symbol, yahoo_symbol=yahoo_sym, chart_range=TOTAL_RETURN_CHART_RANGE,
                    technical_fallback=True, **price_options(symbol))
            except Exception as exc:
                history = {'status': 'missing', 'reason': '가격 공급 조회 실패 (' + type(exc).__name__ + ')'}
            extended[yahoo_sym] = history if isinstance(history, dict) else {
                'status': 'missing', 'reason': '가격 공급 응답 형식을 확인할 수 없습니다.'}
        return extended[yahoo_sym]

    def for_technical(symbol, *, yahoo_symbol):
        if symbol in eligible:
            return technical_price_window(long_history(symbol, yahoo_symbol))
        return get_price_history(symbol, yahoo_symbol=yahoo_symbol, **price_options(symbol))

    result = run_technical_agent(snapshot, sources, config, for_technical, dossiers=dossiers)
    try:
        histories = {symbol: long_history(symbol, ticker) for symbol, ticker in eligible.items()}
        histories.update(blocked)
        fx_history = None
        if any(positions[symbol]['currency'] == 'USD' for symbol in eligible):
            try:
                fx_history = get_price_history(FX_SYMBOL, chart_range=TOTAL_RETURN_CHART_RANGE)
            except Exception as exc:
                fx_history = {'status': 'missing', 'reason': '환율 공급 조회 실패 (' + type(exc).__name__ + ')'}
        report_at = stamp(scenario['report_as_of'])
        if report_at:
            for symbol in eligible:
                history = histories[symbol]
                if history.get('source') != YAHOO_SOURCE or not history.get('adjusted_closes'):
                    row = positions[symbol]
                    imported = import_rolling_history(symbol, row['currency'], row.get('market'), report_at)
                    if imported:
                        histories[symbol] = imported
            if fx_history is not None and (fx_history.get('status') != 'ok' or not fx_history.get('closes')):
                fx_history = import_rolling_history(FX_SYMBOL, 'KRW', None, report_at) or fx_history
        result['portfolio_scenarios'] = calculate_scenarios(snapshot, histories, fx_history, scenario['report_as_of'],
                                                           allow_local_imports=True)
    except Exception as exc:
        result['portfolio_scenarios'] = {**scenario, 'status': 'unavailable',
                                         'reason': '시나리오 계산 실패 (' + type(exc).__name__ + ')'}
    return result


def _run_research_agents(model, snapshot, portfolio, macro):
    print('[시작] 독립 거시 분석 → 종목별 심층 분석 → 기업·거시 연결', flush=True)
    try:
        result = cast(dict[str, object], run_agents(model, snapshot, portfolio, macro))
    except Exception as exc:
        message = '분석 파이프라인 구조 검증 실패 (' + type(exc).__name__ + '). 진단 테스트를 실행하세요.'
        result: dict[str, object] = {k: failure(message) for k in ('portfolio', 'macro', 'synthesis')}
        # Keep safely collected sources available for diagnosis/replay even when
        # pipeline structure fails. Conflicting IDs are omitted explicitly.
        from agents import checked_sources
        pool=portfolio.get('sources',[])+macro.get('sources',[])
        try:sources=checked_sources(pool)
        except Exception:sources=[]
        result.update(sources=sources, complete=False, created_at=now(), warnings=[message],
                      diagnostics={'pipeline_error':type(exc).__name__})
    return result


def record_section_status(result, portfolio=None, macro=None, *, preserve_stages=(), expected_symbols=()):
    status = build_section_status(result, portfolio, macro, expected_symbols=expected_symbols)
    sections = status['sections']
    previous = result.get('section_status') or {}
    for key in ('collection_portfolio', 'collection_macro'):
        if key not in sections and key in previous:
            sections[key] = previous[key]
            scope = key.removeprefix('collection_')
            symbols = [c.get('symbol') for c in
                       (result.get('research_v2') or {}).get('companies', [])
                       if isinstance(c, dict) and c.get('symbol')] \
                if isinstance(result.get('research_v2'), dict) else []
            gap_warnings = [warning for warning in previous[key].get('warnings', [])
                            if isinstance(warning, str)
                            and not informational_collection_warning(
                                warning, symbols if scope == 'portfolio' else (),
                                scope=scope, sources=result.get('sources', []))]
            if previous[key].get('status') in ('partial', 'failed') \
                    and previous[key].get('warnings') \
                    and not gap_warnings and result.get('sources'):
                # Stored verdict rested only on now-informational or
                # substitute-channel-offset warnings.
                sections[key] = {**previous[key], 'status': 'completed'}
                sections[key].pop('reason', None)
            elif previous[key].get('status') == 'failed':
                status['missing_items'].append({'section': key,
                    'reason': previous[key].get('reason', '수집된 출처 없음')})
            elif previous[key].get('status') == 'partial':
                for warning in gap_warnings:
                    status['missing_items'].append({'section': key, 'reason': warning})
    result['section_status'] = sections
    for role, section_key in (('portfolio', 'companies'), ('macro', 'macro'), ('synthesis', 'synthesis')):
        if role in preserve_stages:
            continue
        stage = result[role]
        section = sections[section_key]
        if role == 'portfolio' and not sections['companies']['companies']:
            stage['section_status'] = _stage_status(stage)['status']
        else:
            stage['section_status'] = section['status']
        if section.get('reason'):
            stage['reason'] = section['reason']
        else:
            stage.pop('reason', None)
    # Coverage-topic gaps stay in missing_items as a checklist, but every
    # other missing item — collection warnings, stage/company/link
    # failures, technical analysis and price history — makes the report
    # partial. complete=True must never coexist with partial reasons.
    # Deliberate design: an unmet coverage topic means no insight for that
    # topic passed review, which is disclosed per topic in missing_items
    # and the coverage checklist; it does not mean a pipeline stage is
    # unfinished, so by itself it neither enters partial_reasons nor
    # clears complete. Only stage/collection incompleteness does that.
    result['partial_reasons'] = list(dict.fromkeys(
        item['reason'] for item in status['missing_items'] if item['section'] != 'coverage'))
    result['missing_items'] = status['missing_items']
    result['checklist_items'] = status.get('checklist_items', [])
    result['complete'] = bool(result.get('complete')) and not result['partial_reasons'] \
        and not result.get('preliminary') \
        and all(section.get('status') == 'completed' for section in sections.values())
    result['report_status'] = 'complete' if result['complete'] else 'partial'
    diagnostics = cast(dict[str, object], result.setdefault('diagnostics', {}))
    diagnostics['section_status'] = status['sections']
    diagnostics['missing_items'] = status['missing_items']
    diagnostics['checklist_items'] = status.get('checklist_items', [])
    research_v2 = cast(dict[str, object] | None, result.get('research_v2'))
    if research_v2 is not None:
        research_v2['section_status'] = sections
        research_v2['missing_items'] = status['missing_items']
        research_v2['checklist_items'] = status.get('checklist_items', [])
        if 'price_history_status' in result:
            research_v2['price_history_status'] = result['price_history_status']



def attach_usage(result, model, calls):
    """Record call/token/cost usage and the actual response model names.

    Unpriced calls stay visible as unmeasured (never zero), and a
    requested name such as ``default`` is not presented as the confirmed
    response model when the provider did not report one.
    """
    from model_usage import usage_summary
    backend = getattr(model, 'backend', 'fixture')
    summary = usage_summary(calls, backend)
    result['usage'] = summary
    result['model'] = {'backend': backend,
                       'model': getattr(model, 'model', 'fixture'),
                       'response_models': summary['response_models'],
                       'model_name_confirmed': summary['model_name_confirmed']}
    diagnostics = result.setdefault('diagnostics', {})
    diagnostics['usage'] = summary
    deep = result.get('research_v2')
    if isinstance(deep, dict):
        deep['usage'] = summary
    return summary


def collect_research(model, snapshot, config, *, on_base_report=None):
    scenario = _scenario_placeholder(snapshot, config, now())
    expected_symbols = [p['symbol'] for p in snapshot.get('positions', [])]
    guard = getattr(model, 'budget_guard', None)
    budget_preflight = None
    if guard is not None:
        if isinstance(config, dict) and isinstance(config.get('budget'), dict):
            from budget_guard import load_budget_settings
            guard.settings = load_budget_settings(config)
        guard.begin_run()
        # Refuse to start when the estimate already exceeds a cap; warn
        # (and record) when caps or pricing are missing.
        budget_preflight = guard.preflight(len(snapshot.get('positions', [])))
        for warning in budget_preflight['warnings']:
            print('[예산] ' + warning, flush=True)
    first_call = len(getattr(model, 'telemetry', []))
    with progress_wait('기업·거시 자료 수집'):
        with ThreadPoolExecutor(max_workers=2) as pool:
            p = pool.submit(_collect_with_retry, portfolio_bundle, snapshot, config)
            m = pool.submit(_collect_with_retry, macro_bundle, config)
            portfolio, macro = p.result(), m.result()
    print(f'[수집 결과] 기업 근거 {len(portfolio.get("sources", []))}개 / '
          f'거시 근거 {len(macro.get("sources", []))}개', flush=True)
    print('[시작] 기술적 분석 · 종목별 가격 이력 수집', flush=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        price_sections = pool.submit(_run_price_sections, snapshot, portfolio['sources'] + macro['sources'],
                                     config, scenario, portfolio.get('dossiers'))
        result = _run_research_agents(model, snapshot, portfolio, macro)
        result['portfolio_scenarios'] = scenario
        result['warnings'] = list(dict.fromkeys(snapshot.get('warnings', []) + result.get('warnings', [])))
        calls = copy.deepcopy(getattr(model, 'telemetry', [])[first_call:])
        diagnostics = result.setdefault('diagnostics', {})
        deep = result.get('research_v2')
        telemetry_target = deep if isinstance(deep, dict) else diagnostics
        telemetry_target['model_calls'] = calls
        if isinstance(getattr(model, 'telemetry', None), list):
            del model.telemetry[:first_call]
        from model_runtime import runtime_info
        diagnostics['runtime'] = runtime_info()
        attach_usage(result, model, calls)
        if guard is not None:
            diagnostics['budget'] = {**budget_preflight, **guard.status()}
            result['budget'] = diagnostics['budget']
        if on_base_report is not None and not price_sections.done():
            # Intermediate save: explicitly preliminary, never complete,
            # and the comparison baseline must not advance on it.
            preliminary = copy.deepcopy(result)
            preliminary['preliminary'] = True
            record_section_status(preliminary, portfolio, macro, expected_symbols=expected_symbols)
            try:
                on_base_report(preliminary)
            except OSError as exc:
                print('중간 보고서 저장 실패 (' + type(exc).__name__ + '); 최종 보고서 저장을 계속합니다.', flush=True)
            result['preliminary'] = False
        try:
            result.update(price_sections.result())
        except Exception as exc:
            reason = '기술적 분석 실행 실패 (' + type(exc).__name__ + ')'
            result['technical_analysis'] = {
                symbol: {'status': 'missing', 'reason': reason} for symbol in expected_symbols
            }
            result['price_history_status'] = {
                symbol: _price_history_status_entry({'symbol': symbol, 'reason': reason,
                    'yahoo_symbol': _yahoo_symbol_for(symbol, snapshot, config)})
                for symbol in expected_symbols
            }
            if scenario['status'] == 'pending':
                result['portfolio_scenarios'] = {**scenario, 'status': 'unavailable',
                                                 'reason': '가격 이력 처리 실패 (' + type(exc).__name__ + ')'}
    record_section_status(result, portfolio, macro, expected_symbols=expected_symbols)
    return result
