# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SEC/DART clients, bounded cache, filing excerpts and per-issuer financial dossiers."""

from __future__ import annotations
import base64
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import hashlib
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlencode, quote, urlsplit
from zipfile import ZipFile
from defusedxml.ElementTree import fromstring as parse_safe_xml
from common import evidence, now, write_private, decimal
from common import request as _transport_request
from remaining_fixes import FUND_EQUITY_EXPOSURE, OVERSEAS_FINANCING_EXPOSURE
from sec_ifrs_interim import iqm_interim_records, _Tables, _compact
from financials import (
    SEC_REGISTRATION_FORMS,
    SEC_INTERIM_FORMS,
    sec_records,
    dart_records,
    deduplicate_records,
    financial_evidence,
    compute_metrics,
    financial_summaries,
)

SEC_BASE = "https://data.sec.gov"
DART_BASE = "https://opendart.fss.or.kr/api/"

def request(url, *, headers=None, raw=False, timeout=45, attempts=3, max_bytes=40_000_000):
    """Fetch a bounded HTTP response through the unified transport.

    Same policy as ``common.request``: no redirects (a configured
    official-document URL cannot bounce to a private host), public
    hosts only, ``max_bytes`` cap, provider spacing/circuit breaker,
    and Retry-After-aware retries on 429/5xx — SEC/DART rate limits
    are retried here instead of failing the whole collection on the
    first 429, but never before the provider-specified time: a
    Retry-After longer than the retry-wait cap abandons the retry and
    rests the provider in the circuit breaker for the full
    Retry-After, so collection goes partial instead of re-hitting
    SEC/DART early and extending a block. Raises ``NetworkError``
    with the HTTP status preserved.
    """
    return _transport_request(url, headers=headers, raw=raw, timeout=timeout,
                              attempts=min(max(1, attempts), 3), max_bytes=max_bytes,
                              public_only=True)


# Official product pages are fetched at runtime; no fees/holdings are hard-coded.
FUND_DOCUMENTS = {
    'SCHD': [{'title': 'Schwab U.S. Dividend Equity ETF 공식 상품 안내',
              'url': 'https://www.schwabassetmanagement.com/products/schd'}],
    'URA': [{'title': 'Global X Uranium ETF 공식 상품 안내',
             'url': 'https://www.globalxetfs.com/funds/ura'}],
    # Verified reachable 2026-12-30; other issuers' pages were not
    # added unverified -- the SEC EDGAR dynamic channel below covers
    # every U.S. fund without a hard-coded issuer URL.
    'VOO': [{'title': 'Vanguard S&P 500 ETF 공식 상품 안내',
             'url': 'https://investor.vanguard.com/investment-products/etfs/profile/voo'}],
}
FUND_FALLBACK_DOCUMENTS = {
    'SCHD': {'title':'SCHD SEC 요약 투자설명서', 'filed':'2026-02-27', 'document_date':'2026-02-27',
             'identity':'Schwab U.S. Dividend Equity ETF',
             'url':'https://www.sec.gov/Archives/edgar/data/1454889/000110465926020681/tm266454-15_497k.htm'},
    'URA': {'title':'URA SEC 요약 투자설명서', 'filed':'2026-02-27', 'document_date':'2026-03-01',
            'identity':'Global X Uranium ETF',
            'url':'https://www.sec.gov/Archives/edgar/data/1432353/000143235326000203/a497kuranium.htm'},
}
FUND_TOPICS = {
    'fund_objective':['investment objective', "fund’s goal", "fund's goal", 'seeks to provide'],
    'fund_strategy':['principal investment strategies','indexing approach','replication strategy'],
    'fund_risk':['concentration risk','tracking error risk','non-diversified','principal risks'],
    'fund_expenses':['total annual fund operating expenses','total annual operating expenses'],
}
_LOCKS = defaultdict(threading.Lock)
MAP_LOCK = threading.Lock()
# Product type routing only. These are not factual evidence about leverage or fees.
FUNDS = {
    "SOXL",
    "SOXS",
    "TQQQ",
    "SQQQ",
    "VOO",
    "SPY",
    "IVV",
    "QQQ",
    "QQQM",
    "SCHD",
    "SGOV",
    "URA",
    "SMH",
    "SOXX",
}
TOPIC_WORDS = {
    "business": [
        "사업의 내용",
        "사업의 개요",
        "주요 제품",
        "매출 및 수주",
        "revenue",
        "segment",
        "backlog",
        "customer",
        "demand",
    ],
    "profitability": ["수익성", "원가", "영업이익", "margin", "pricing", "cost of", "profit"],
    "cashflow": [
        "현금흐름",
        "유동성",
        "자금조달",
        "cash flow",
        "liquidity",
        "cash used",
        "capital expenditure",
    ],
    "risk": [
        "위험요인",
        "위험관리",
        "소송",
        "risk factor",
        "material weakness",
        "going concern",
        "uncertainty",
        "competition",
    ],
    "capital": [
        "증자",
        "전환사채",
        "자기주식",
        "주식기준",
        "dilution",
        "convertible",
        "stock-based",
        "repurchase",
        "debt",
    ],
    "outlook": [
        "전망",
        "계획",
        "생산능력",
        "설비",
        "guidance",
        "outlook",
        "capacity",
        "milestone",
        "launch",
        "delay",
    ],
}


class OfficialError(RuntimeError):
    """Only provider and safe error code; never a URL containing a secret."""

    def __init__(self, provider, code):
        super().__init__(provider + " [" + str(code) + "]")
        self.provider, self.code = provider, str(code)


def _transient_failure(exc):
    """True only for connection/temporary failures worth a stale fallback.

    Permanent answers (400/401/403/404/410 and other 4xx, redirects,
    oversized or undecodable bodies, blocked URLs) must surface as
    themselves: masking a 404 with a week-old cache would present a
    document the provider says does not exist as if it still did.
    A 403 carrying Retry-After is the provider asking for a rest
    (SEC/DART throttling), not a permanent refusal, so it counts as
    temporary like 408/425/429 and the retryable 5xx set.
    """
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status:
        if status in (408, 425, 429, 500, 502, 503, 504):
            return True
        return status == 403 and getattr(exc, "retry_after", None) is not None
    if getattr(exc, "category", None) in (
            "timeout", "connection", "circuit_open", "deadline"):
        return True
    return isinstance(exc, (TimeoutError, ConnectionError))


def _cache_identity(url, public_params):
    """Credential-free identifier for warnings: host, path, public params.

    Naming the exact document (CIK/accession path, DART corp_code /
    rcept_no params) keeps per-issuer fallback warnings distinct
    under warning deduplication instead of collapsing every issuer's
    stale fallback into one identical line. Query strings and
    credential params are never included.
    """
    parts = urlsplit(str(url))
    identity = (parts.hostname or "") + (parts.path or "")
    params = "&".join(f"{k}={v}" for k, v in sorted(public_params.items()))
    if params:
        identity += "?" + params
    return identity[:200]


class PublicCache:
    # Expired entries may stand in for a failed live request only
    # within this age, only for connection/temporary failures, and
    # only with an explicit warning (see get).
    MAX_STALE_FALLBACK_SECONDS = 7 * 86400

    def __init__(self, root=None):
        self.root = Path(
            root
            or os.getenv("EQUITY_PUBLIC_CACHE")
            or Path(__file__).resolve().parent / "data" / "public_cache"
        )
        # Explicit stale-fallback warnings awaiting the caller;
        # collect_official drains these into the dossier warnings.
        self.fallback_warnings = []

    def drain_fallback_warnings(self):
        warnings, self.fallback_warnings = self.fallback_warnings, []
        return warnings

    def get(self, url, *, provider, headers=None, params=None, raw=False, ttl=3600,
            warnings=None):
        # Cache identity excludes credentials; credentials never reach stored sources/logs.
        public_params = {
            k: v for k, v in (params or {}).items() if k not in ("crtfc_key", "api_key")
        }
        key = hashlib.sha256(
            json.dumps([url, public_params, raw], sort_keys=True).encode()
        ).hexdigest()
        path = self.root / (key + ".json")
        with _LOCKS[key]:
            expired = None  # (age_seconds, value) fallback candidate
            try:
                record = json.loads(path.read_text())
                age = time.time() - record["at"]
                value = base64.b64decode(record["value"]) if raw else record["value"]
                if 0 <= age < ttl:
                    return value
                if 0 <= age <= self.MAX_STALE_FALLBACK_SECONDS:
                    expired = (age, value)
            except (OSError, ValueError, KeyError, TypeError):
                pass
            with _LOCKS[provider]:
                # Spacing and the 429 circuit live in common.provider_gate
                # (SEC 0.4s / DART 0.6s minimum start interval, process-wide);
                # this lock only serialises cache fills per provider.
                try:
                    full = url + ("?" + urlencode(params) if params else "")
                    value = request(
                        full, headers=headers, raw=raw, timeout=45, attempts=3, max_bytes=40_000_000
                    )
                except Exception as exc:
                    if expired is not None and _transient_failure(exc):
                        # Explicit stale fallback: bounded age, named
                        # in warnings with the document identity,
                        # never presented as a live fetch, and never
                        # for a permanent provider answer (403/404).
                        age, value = expired
                        note = (f"{provider} {_cache_identity(url, public_params)}: "
                                "라이브 조회 실패(연결·일시 오류)로 만료 캐시 사용 "
                                f"(약 {age / 3600:.1f}시간 전 수집, TTL {ttl}초 만료; "
                                f"최대 {self.MAX_STALE_FALLBACK_SECONDS // 86400}일 이내만 허용). "
                                "최신 공시를 반영하지 못했을 수 있습니다.")
                        self.fallback_warnings.append(note)
                        if warnings is not None:
                            warnings.append(note)
                        return value
                    # Keep the exception type: a bare "HTTP_0" hid whether
                    # the 2026-12-11 SEC/DART failures were a timeout, a
                    # refused connection, or a TLS/DNS error. HTTPError
                    # carries .status (e.g. 403/429); URLError does not,
                    # so "HTTP_0/URLError" now means "no HTTP response".
                    category = getattr(exc, "category", None)
                    raise OfficialError(
                        provider, "HTTP_" + str(getattr(exc, "status", 0))
                        + "/" + (category or type(exc).__name__)
                    ) from None
            if (
                provider == "DART"
                and not raw
                and (not isinstance(value, dict) or value.get("status") not in ("000", "013"))
            ):
                raise OfficialError(
                    "DART",
                    (
                        value.get("status", "INVALID_RESPONSE")
                        if isinstance(value, dict)
                        else "INVALID_RESPONSE"
                    ),
                )
            # A live DART error status is not masked by stale cache:
            # only transport failures fall back (above), with a warning.
            if raw:
                payload = value
                if isinstance(payload, memoryview):
                    payload = payload.tobytes()
                if not isinstance(payload, (bytes, bytearray)):
                    raise OfficialError(provider, "INVALID_RESPONSE")
                stored = {"at": time.time(), "value": base64.b64encode(payload).decode()}
            else:
                stored = {"at": time.time(), "value": value}
            write_private(path, stored)
            return value


def zip_documents(payload, max_total=80_000_000):
    if not isinstance(payload, bytes) or not payload.startswith(b"PK"):
        raise OfficialError("DART", "ZIP_EXPECTED")
    with ZipFile(io.BytesIO(payload)) as archive:
        entries = [
            f
            for f in archive.infolist()
            if not f.is_dir() and f.filename.lower().endswith((".xml", ".html", ".htm"))
        ]
        if (
            len(entries) > 100
            or sum(f.file_size for f in entries) > max_total
            or any(f.file_size > max_total for f in entries)
        ):
            raise OfficialError("DART", "ZIP_SIZE_LIMIT")
        # Read in memory; archive paths are never extracted to the filesystem.
        return [(f.filename, archive.read(f)) for f in entries]


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.depth = 0
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = (
            tag in ("script", "style", "head", "ix:header", "ix:hidden")
            or "hidden" in attrs
            or bool(re.search(r"display\s*:\s*none", attrs.get("style") or "", re.I))
        )
        # HTML void elements must not increase a hidden stack.
        if tag not in (
            "br",
            "hr",
            "img",
            "input",
            "meta",
            "link",
            "wbr",
            "source",
            "area",
            "base",
            "embed",
            "param",
            "track",
            "col",
        ):
            self.hidden.append((tag, hidden))
            if hidden:
                self.depth += 1
        if not self.depth and tag in (
            "p",
            "div",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "section",
            "br",
            "title",
            "tu",
        ):
            self.parts.append("\n")
        elif not self.depth and tag in ("td", "th", "te"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        idx = next(
            (i for i in range(len(self.hidden) - 1, -1, -1) if self.hidden[i][0] == tag), None
        )
        if idx is not None:
            self.depth -= sum(int(x[1]) for x in self.hidden[idx:])
            del self.hidden[idx:]
        if not self.depth and tag in (
            "p",
            "div",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "section",
            "title",
            "tu",
        ):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.depth:
            self.parts.append(data)


def document_text(payload):
    if payload.lstrip().startswith(b"%PDF"):
        raise OfficialError("DOCUMENT", "PDF_NOT_SUPPORTED")
    text = None
    for encoding in ("utf-8", "euc-kr", "cp949"):
        try:
            text = payload.decode(encoding)
            break
        except UnicodeDecodeError:
            pass
    if text is None:
        raise OfficialError("DOCUMENT", "ENCODING")
    parser = TextExtractor()
    parser.feed(text)
    paragraphs = [re.sub(r"\s+", " ", p).strip() for p in "".join(parser.parts).split("\n")]
    return "\n".join(p for p in paragraphs if p)


def excerpt_sources(payload, *, symbol, provider, title, url, filed, event_key, limit=8, topics=None):
    text = document_text(payload)
    if len(text) < 80:
        raise OfficialError(provider, "NO_READABLE_TEXT")
    digest = hashlib.sha256(text.encode()).hexdigest()
    # Disjoint excerpts; stable offsets into normalized document text.
    chunks = []
    offset = 0
    for para in text.split("\n"):
        for pos in range(0, len(para), 1000):
            chunk = para[pos : pos + 1000]
            if len(chunk) >= 60:
                chunks.append((offset + pos, chunk))
        offset += len(para) + 1
    selected = []
    used = set()
    # Event disclosures often announce a consequential agreement/closing in
    # the first narrative after a numbered item. Preserve that statement
    # before keyword ranking pulls unrelated covenant/risk boilerplate.
    if provider == "SEC" and re.fullmatch(r"8-K(?:/A)?", title):
        item_priority = {item: i for i, item in enumerate((
            "2.01", "1.01", "1.02", "2.02", "2.03", "3.02", "5.02", "7.01", "8.01"))}
        headings = list(re.finditer(r"(?im)^[ \t]*item[ \t]*(\d\.\d{2})\b", text))
        # Prefer actual body headings over a preceding table of contents.
        candidates = []
        for index, match in enumerate(headings):
            item = match.group(1)
            if item not in item_priority:
                continue
            stop = min(len(text), match.start() + 1000,
                       headings[index + 1].start() if index + 1 < len(headings) else len(text))
            raw = text[match.start():stop]
            candidate = raw.strip()
            if len(candidate) >= 100 and len(candidate.split()) >= 14:
                start = match.start() + len(raw) - len(raw.lstrip())
                candidates.append((item_priority[item], start, item, candidate))
        seen_items = set()
        for _, start, item, candidate in sorted(candidates, key=lambda c: (c[0], -c[1])):
            if item in seen_items:
                continue
            if len(selected) >= min(2, limit):
                break
            seen_items.add(item)
            selected.append(("event_summary", start, candidate))
            used.add(start)
    event_spans = [(off, off + len(chunk)) for topic, off, chunk in selected if topic == "event_summary"]
    def overlaps_event(off, chunk):
        return any(off < end and off + len(chunk) > start for start, end in event_spans)
    for topic, words in (TOPIC_WORDS if topics is None else topics).items():
        ranked = sorted(
            (
                (sum(chunk.lower().count(w.lower()) for w in words), off, chunk)
                for off, chunk in chunks
            ),
            key=lambda x: (-x[0], x[1]),
        )
        for score, off, chunk in ranked:
            if score and off not in used and not overlaps_event(off, chunk):
                selected.append((topic, off, chunk))
                used.add(off)
                break
    for off, chunk in chunks:
        if len(selected) >= limit:
            break
        if off not in used and not overlaps_event(off, chunk):
            selected.append(("context", off, chunk))
            used.add(off)
    selected = selected[:limit]
    pattern = (FUND_EQUITY_EXPOSURE if topics == FUND_TOPICS else
               OVERSEAS_FINANCING_EXPOSURE if provider == 'DART' else None)
    if pattern is not None and not any(pattern.search(chunk) for _, _, chunk in selected):
        match = pattern.search(text)
        if match:
            start = max(0, match.start() - 200)
            end = min(len(text), match.end() + 600)
            selected.append(('거시 연결 근거', start, text[start:end]))
    sources = []
    for topic, off, chunk in selected:
        sources.append(
            evidence(
                provider,
                f"{symbol} {title} · {topic} · 문자 {off}",
                url,
                chunk,
                filed + "T00:00:00+00:00" if filed else None,
                kind="filing_excerpt",
                symbols=[symbol],
                primary=True,
                content_scope="공시/공식문서 본문 일부 발췌; 전체 문서 검토 아님; 표 문맥 누락 가능",
                document_sha256=digest,
                excerpt_start=off,
                excerpt_end=off + len(chunk),
                event_key=event_key,
            )
        )
    return sources


def sec_cik(value):
    text = str(value)
    if not re.fullmatch(r"\d{1,10}", text) or int(text) <= 0:
        raise OfficialError("SEC", "INVALID_CIK")
    return text.zfill(10)


# SEC CIK identifies the issuer rather than its ADS trading currency.
# IQM's official IFRS consolidated statements are EUR-denominated:
# https://www.sec.gov/Archives/edgar/data/2113060/000119312526448359/iqmx-ex99_1.htm
SEC_REPORTING_CURRENCIES = {"0002113060": "EUR"}


def sec_earnings_exhibit_names(index_html, directory_names):
    """Resolve a SEC filing's EX-99 document types, not filenames alone.

    Only simple filenames present in its same-accession directory listing
    can be returned. No links from index HTML are followed or trusted.
    """
    try:
        parser = _Tables()
        parser.feed(index_html.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return []
    if parser.depth:
        return []
    result = []
    for _, rows in parser.tables:
        for row in rows:
            cells = _compact(row)
            if len(cells) != 5 or not cells[0].isdigit() or not cells[-1].replace(',', '').isdigit():
                continue
            _, _, name, form, _ = cells
            if (re.fullmatch(r"EX-99(?:\.\d+)?", form, re.I)
                and name in directory_names and re.fullmatch(r"[\w.-]+\.html?", name, re.I)
                and name not in result):
                result.append(name)
    return result[:3]


class SEC:
    def __init__(self, cache, user_agent=None):
        # Hosted mode injects the operator's declared identity from
        # platform settings; the local app keeps reading its .env.
        ua = (user_agent if user_agent is not None
              else os.getenv("SEC_USER_AGENT", "")).strip()
        if not re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", ua):
            raise OfficialError("SEC", "SEC_USER_AGENT_REQUIRED")
        self.headers = {"User-Agent": ua, "Accept-Encoding": "identity"}
        self.cache = cache

    def get(self, url, ttl=3600, raw=False):
        return self.cache.get(url, provider="SEC", headers=self.headers, ttl=ttl, raw=raw)

    def resolve(self, symbol, override=None):
        if override:
            return sec_cik(override)
        with MAP_LOCK:
            tickers = self.get("https://www.sec.gov/files/company_tickers.json", ttl=86400)
        matches = {
            sec_cik(r["cik_str"])
            for r in tickers.values()
            if r.get("ticker", "").upper().replace(".", "-") == symbol.upper().replace(".", "-")
        }
        if len(matches) != 1:
            raise OfficialError("SEC", "CIK_MAPPING_NOT_UNIQUE")
        return matches.pop()

    def collect(self, symbol, cfg):
        cik = self.resolve(cfg.get("issuer_symbol", symbol), cfg.get("cik"))
        out = {"sources": [], "records": [], "warnings": [], "filings": [], "cik": cik}
        try:
            payload = self.get(SEC_BASE + "/api/xbrl/companyfacts/CIK" + cik + ".json")
            if str(payload.get("cik", "")).lstrip("0") != str(int(cik)):
                raise OfficialError("SEC", "CIK_RESPONSE_MISMATCH")
            rows, notes = sec_records(
                payload, symbol, cfg.get("reporting_currency", SEC_REPORTING_CURRENCIES.get(cik, "USD")), now()[:10]
            )
            for row in rows:
                row["cik"] = str(int(cik))
            out["records"] = rows
            out["warnings"] += notes
        except Exception as exc:
            out["warnings"].append(symbol + " 재무 API: " + safe_error(exc))
        try:
            payload = self.get(SEC_BASE + "/submissions/CIK" + cik + ".json")
            if str(payload.get("cik", "")).lstrip("0") != str(int(cik)):
                raise OfficialError("SEC", "SUBMISSIONS_CIK_MISMATCH")
            tickers = payload.get('tickers')
            out['eps_listing_confirmed'] = (isinstance(tickers, list) and tickers == [symbol]
                                            and cfg.get('issuer_symbol', symbol) == symbol)
            recent = payload.get("filings", {}).get("recent", {})
            rows = []
            for i, form in enumerate(recent.get("form", [])):
                try:
                    filed = recent["filingDate"][i]
                    acc = recent["accessionNumber"][i]
                    doc = recent["primaryDocument"][i]
                    if filed > now()[:10] or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", acc):
                        continue
                    if form not in (
                        "10-K",
                        "10-Q",
                        "10-K/A",
                        "10-Q/A",
                        "20-F",
                        "20-F/A",
                        "40-F",
                        "40-F/A",
                        "8-K",
                        "8-K/A",
                        *SEC_INTERIM_FORMS,
                        # Registration statements: a newly listed
                        # issuer may have no periodic report yet.
                        *SEC_REGISTRATION_FORMS,
                    ):
                        continue
                    if (
                        not doc
                        or ".." in doc
                        or doc.startswith("/")
                        or not re.fullmatch(r"[\w.\-/]+", doc)
                    ):
                        continue
                    url = (
                        "https://www.sec.gov/Archives/edgar/data/"
                        + str(int(cik))
                        + "/"
                        + acc.replace("-", "")
                        + "/"
                        + quote(doc, safe="/")
                    )
                    items = recent.get("items", [])
                    row = dict(form=form, filed=filed, accession=acc, url=url)
                    if i < len(items) and isinstance(items[i], str):
                        row["items"] = items[i]
                    rows.append(row)
                except (KeyError, IndexError, TypeError):
                    continue
            rows.sort(key=lambda r: (r["filed"], r["accession"]), reverse=True)
            # Guaranteed latest periodic + annual before event reports: not just the first N filings.
            periodic = next(
                (r for r in rows if r["form"].startswith(("10-Q", "10-K", "20-F", "40-F"))), None
            )
            annual = next((r for r in rows if r["form"].startswith(("10-K", "20-F", "40-F"))), None)
            registration = next(
                (r for r in rows if r["form"] in SEC_REGISTRATION_FORMS), None)
            if periodic is None and registration is not None:
                # No periodic report yet: the registration statement
                # is the primary document, named as pre-listing.
                periodic = registration
                out["warnings"].append(
                    symbol + ": 상장 후 정기보고서(10-K/10-Q 등)가 아직 없어 "
                    + registration["form"]
                    + " 등록신고서를 주 공시로 사용합니다. 상장 전 재무·공모 조건 기준이며 "
                    "후속 정기보고서에서 수정될 수 있습니다.")
            all_events = [r for r in rows if r["form"].startswith(("8-K", "6-K"))]
            events = all_events[:2]
            selected = []
            for row in [periodic, annual, *events]:
                if row and row not in selected:
                    selected.append(row)
            for row in rows[:12]:
                out["filings"].append(row)
                out["sources"].append(
                    evidence(
                        "SEC",
                        symbol + " " + row["form"] + " 공시 접수",
                        row["url"],
                        json.dumps(row, ensure_ascii=False),
                        row["filed"] + "T00:00:00+00:00",
                        kind="filing_index",
                        primary=True,
                        symbols=[symbol],
                        event_key="SEC:" + row["accession"],
                        content_scope="공시 목록·접수 사실만; 본문 근거 아님",
                    )
                )
            for row in selected[: int(cfg.get("max_documents", 3))]:
                try:
                    out["sources"] += excerpt_sources(
                        self.get(row["url"], ttl=86400, raw=True),
                        symbol=symbol,
                        provider="SEC",
                        title=row["form"],
                        url=row["url"],
                        filed=row["filed"],
                        event_key="SEC:" + row["accession"],
                        limit=6,
                    )
                except Exception as exc:
                    out["warnings"].append(symbol + " " + row["form"] + " 본문: " + safe_error(exc))
            # Earnings releases can be buried behind administrative events.
            # Domestic 8-K Item 2.02 identifies results; 6-K has no comparable
            # item code, so inspect a bounded set of recent foreign exhibits.
            # Do not infer that the latest regulatory notice is earnings.
            earnings_events = [r for r in all_events if r["form"].startswith("8-K")
                              and "2.02" in re.split(r"[,;\s]+", r.get("items", ""))]
            foreign_events = [r for r in all_events if r["form"] in SEC_INTERIM_FORMS]
            unknown_domestic = [r for r in all_events if r["form"].startswith("8-K") and not r.get("items")]
            candidates = earnings_events[:2] + foreign_events[:12] + unknown_domestic[:2]
            found_earnings = False
            found_table = False
            reporting_currency = cfg.get("reporting_currency", SEC_REPORTING_CURRENCIES.get(cik, "USD"))
            needs_table = cik == "0002113060" and reporting_currency == "EUR"
            for row in candidates:
                if found_earnings and (not needs_table or found_table):
                    break
                try:
                    base = row["url"].rsplit("/", 1)[0]
                    index = self.get(base + "/index.json", ttl=86400)
                    directory_names = {x["name"] for x in index.get("directory", {}).get("item", [])
                                       if isinstance(x, dict) and isinstance(x.get("name"), str)}
                    conventional = sorted(name for name in directory_names
                        if re.search(r"(ex[\-_]?99|exhibit[\-_]?99|dex99)", name, re.I)
                        and re.fullmatch(r"[\w.-]+\.html?", name, re.I))
                    typed = []
                    for index_name in (row["accession"] + "-index.html", row["accession"] + "-index.htm"):
                        if index_name in directory_names:
                            try:
                                typed = sec_earnings_exhibit_names(self.get(base + "/" + index_name, ttl=86400, raw=True), directory_names)
                            except Exception as exc:
                                out["warnings"].append(symbol + " 실적 첨부: " + safe_error(exc))
                            break
                    exhibits = typed or conventional
                    for name in exhibits[:3]:
                        try:
                            url = base + "/" + name
                            raw = self.get(url, ttl=86400, raw=True)
                            body = document_text(raw)
                            # A heading plus financial marker avoids premature
                            # selection of ordinary shareholder notices.
                            if not (re.search(r"\b(?:interim report|financial results|quarterly results|annual results|financial statements|reports results|financial highlights)\b", body, re.I)
                                    and re.search(r"\b(?:cash flows?|operating profit|operating loss|operating income|cash and cash equivalents|revenue)\b", body, re.I)):
                                continue
                            excerpts = excerpt_sources(
                                raw, symbol=symbol, provider="SEC",
                                title=row["form"] + " 실적 Exhibit 99", url=url,
                                filed=row["filed"], event_key="SEC:" + row["accession"], limit=6,
                            )
                            fallback_rows = iqm_interim_records(raw, symbol=symbol, cik=cik, row=row, url=url,
                                currency=reporting_currency)
                            if not excerpts and not fallback_rows:
                                continue
                            if not found_earnings or fallback_rows:
                                out["sources"] += excerpts
                            def record_key(r):
                                return tuple(r.get(k) for k in ("metric", "start", "end", "basis", "scope", "unit"))
                            present = {record_key(r) for r in out["records"]}
                            out["records"] += [r for r in fallback_rows if record_key(r) not in present]
                            found_earnings = True
                            found_table = found_table or bool(fallback_rows)
                            if not needs_table or found_table:
                                break
                        except Exception as exc:
                            # One failed exhibit must not suppress its valid sibling.
                            out["warnings"].append(symbol + " 실적 첨부: " + safe_error(exc))
                except Exception as exc:
                    out["warnings"].append(symbol + " 실적 첨부: " + safe_error(exc))
            if candidates and not found_earnings:
                out["warnings"].append(symbol + ": 최근 실적 공시 후보의 첨부파일 자동 식별 불가 (검색 범위 제한)")
            out["warnings"].append(
                symbol
                + ": SEC 최근 submissions 범위만 조회; 공시 본문 일부·첨부 일부 발췌. 기업별 확장 태그·사업부 수치 자동 정규화 제외."
            )
        except Exception as exc:
            out["warnings"].append(symbol + " 공시 목록: " + safe_error(exc))
        return out


def _listing_cut_warning(symbol, label, cut):
    """Warning naming the actual DART listing truncation reason."""
    if cut == "cap":
        return symbol + f": {label} 목록 300건 상한으로 일부 누락"
    if isinstance(cut, str) and cut.startswith("page_failed:"):
        _, _, rest = cut.partition(":")
        page, _, cause = rest.partition(":")
        detail = f" ({cause})" if cause else ""
        return symbol + f": {label} 목록 {page}페이지 조회 실패{detail}로 일부 누락"
    return symbol + f": {label} 목록 일부 누락"


class DART:
    def __init__(self, cache, api_key=None, *, cache_only=False):
        # Hosted mode injects the effective key explicitly (the
        # account's own data-BYOK key first, else the operator
        # key from platform settings); a personal local key must
        # never arm hosted collection by ambient environment.
        # cache_only is the hosted no-key path: the adapter
        # serves only an already cached public original and
        # refuses live requests, so an empty key is explicit
        # and never falls back to the environment.
        self.key = (api_key if api_key is not None
                    else os.getenv("DART_API_KEY", "")).strip()
        self.cache = cache
        if cache_only:
            self.key = ""
        elif not self.key:
            raise OfficialError("DART", "DART_API_KEY_REQUIRED")

    def get(self, path, params=None, raw=False, ttl=3600):
        result = self.cache.get(
            DART_BASE + path,
            provider="DART",
            params={"crtfc_key": self.key, **(params or {})},
            raw=raw,
            ttl=ttl,
        )
        if raw:
            return result
        if not isinstance(result, dict):
            raise OfficialError("DART", "INVALID_RESPONSE")
        if result.get("status") == "013":
            return {"status": "013", "list": []}
        if result.get("status") != "000":
            raise OfficialError("DART", result.get("status", "UNKNOWN"))
        return result

    def resolve(self, symbol, override=None):
        if override:
            if not re.fullmatch(r"\d{8}", str(override)):
                raise OfficialError("DART", "INVALID_CORP_CODE")
            return str(override)
        with MAP_LOCK:
            docs = zip_documents(self.get("corpCode.xml", raw=True, ttl=86400))
        result = set()
        for _, data in docs:
            root = parse_safe_xml(
                data,
                forbid_dtd=True,
                forbid_entities=True,
                forbid_external=True,
            )
            for row in root.findall("list"):
                if (row.findtext("stock_code") or "").strip() == symbol:
                    code = (row.findtext("corp_code") or "").strip()
                    if re.fullmatch(r"\d{8}", code):
                        result.add(code)
        if len(result) != 1:
            raise OfficialError("DART", "CORP_MAPPING_NOT_UNIQUE")
        return result.pop()

    def listing(self, corp, regular=False):
        # DART dates are Korean filing dates: the end date is today
        # in Asia/Seoul, not UTC (which lags a day each KST morning).
        today = datetime.now(ZoneInfo('Asia/Seoul')).date()
        params = {
            "corp_code": corp,
            "bgn_de": (today - timedelta(days=800 if regular else 120)).strftime("%Y%m%d"),
            "end_de": today.strftime("%Y%m%d"),
            "last_reprt_at": "Y",
            "page_count": 100,
            "sort": "date",
            "sort_mth": "desc",
        }
        if regular:
            params["pblntf_ty"] = "A"
        rows = []
        # Truncation reason, kept distinct: "cap" (more pages exist past
        # the 3-page/300-row limit) vs "page_failed:<page>:<cause>" (a
        # later page errored). Collapsing both into one flag mislabels
        # a page failure as the 300-row cap in the warning.
        truncated = None
        for page in range(1, 4):
            try:
                response = self.get("list.json", {**params, "page_no": page})
            except Exception as exc:
                if not rows:
                    raise
                # A later page failing must not discard the pages already
                # collected; report the truncation instead.
                truncated = f"page_failed:{page}:{safe_error(exc)}"
                break
            rows += response.get("list", [])
            if page >= int(response.get("total_page", 0)):
                break
            if page == 3:
                truncated = "cap"
        return rows, truncated

    def collect(self, symbol, cfg):
        corp = self.resolve(cfg.get("issuer_symbol", symbol), cfg.get("corp_code"))
        out = {"sources": [], "records": [], "warnings": [], "filings": [], "corp_code": corp}
        out['eps_listing_confirmed'] = (symbol.endswith('0') and cfg.get('issuer_symbol', symbol) == symbol
                                        and not cfg.get('corp_code'))
        try:
            regular, cut = self.listing(corp, True)
        except Exception as exc:
            # Partial collection with the reason recorded: recent filings
            # below may still succeed, and the gap stays visible instead
            # of the whole issuer dropping out of the bundle.
            regular, cut = [], None
            out["warnings"].append(symbol + " 정기공시 목록: " + safe_error(exc)
                                   + "; 재무 정규화·정기공시 본문 생략, 부분 수집으로 진행")
        if cut:
            out["warnings"].append(_listing_cut_warning(symbol, "정기공시", cut))
        try:
            events, cut = self.listing(corp)
            if cut:
                out["warnings"].append(_listing_cut_warning(symbol, "최근공시", cut))
        except Exception as exc:
            events = []
            out["warnings"].append(symbol + " 최근공시: " + safe_error(exc))
        all_rows = {
            r["rcept_no"]: r
            for r in [*regular, *events]
            if re.fullmatch(r"\d{14}", str(r.get("rcept_no", "")))
        }
        ranked = sorted(all_rows.values(), key=lambda r: r["rcept_no"], reverse=True)
        for r in ranked[:12]:
            acc = r["rcept_no"]
            url = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + acc
            row = dict(title=r["report_nm"], accession=acc, filed=r.get("rcept_dt", ""), url=url)
            out["filings"].append(row)
            out["sources"].append(
                evidence(
                    "DART",
                    symbol + " " + r["report_nm"],
                    url,
                    json.dumps(row, ensure_ascii=False),
                    f"{acc[:4]}-{acc[4:6]}-{acc[6:8]}T00:00:00+00:00",
                    kind="filing_index",
                    primary=True,
                    symbols=[symbol],
                    event_key="DART:" + acc,
                    content_scope="공시 목록·접수 사실만; 본문 근거 아님",
                )
            )
        # Choose reporting periods from actual submitted reports, never an assumed latest quarter.
        periods = {}
        for r in sorted(regular, key=lambda r: r.get("rcept_no", ""), reverse=True):
            m = re.search(r"\((\d{4})\.(\d{2})\)", r.get("report_nm", ""))
            if not m:
                continue
            year, month = map(int, m.groups())
            code = {3: "11013", 6: "11012", 9: "11014", 12: "11011"}.get(month)
            if code:
                periods.setdefault((year, code), r)
        if int(cfg.get("fiscal_end_month", 12)) != 12:
            out["warnings"].append(
                symbol + ": 비12월 결산 DART 자동 기간 매핑 미지원; 재무 정규화 생략"
            )
            periods = {}
        ordered = sorted(
            periods,
            key=lambda x: (x[0], {"11013": 3, "11012": 6, "11014": 9, "11011": 12}[x[1]]),
            reverse=True,
        )
        selected = ordered[:4]
        if ordered:
            prior = (ordered[0][0] - 1, ordered[0][1])
            if prior in periods and prior not in selected:
                selected.append(prior)
        # Choose a single accounting scope across every comparison period.
        scope = cfg.get("fs_div", "CFS")
        if scope not in ("CFS", "OFS"):
            raise OfficialError("DART", "INVALID_FS_DIV")
        for year, code in selected:
            try:
                response = self.get(
                    "fnlttSinglAcntAll.json",
                    dict(corp_code=corp, bsns_year=year, reprt_code=code, fs_div=scope),
                )
                raw_rows = response.get("list", [])
                if any(r.get("corp_code") != corp for r in raw_rows):
                    raise OfficialError("DART", "CORP_RESPONSE_MISMATCH")
                rows, notes = dart_records(
                    raw_rows, symbol, year, code, scope, cfg.get("reporting_currency", "KRW")
                )
                out["records"] += rows
                out["warnings"] += notes
            except Exception as exc:
                out["warnings"].append(symbol + f" {year}/{code} 재무 API: " + safe_error(exc))
        latest = next((periods[p] for p in ordered), None)
        annual = next((periods[p] for p in ordered if p[1] == "11011"), None)
        event = next(
            (
                r
                for r in ranked
                if re.search(
                    r"주요사항|공급계약|잠정|영업실적|증자|전환사채", r.get("report_nm", "")
                )
            ),
            None,
        )
        docs = []
        for row in (latest, annual, event):
            if row and row not in docs:
                docs.append(row)
        for row in docs[: int(cfg.get("max_documents", 3))]:
            acc = row["rcept_no"]
            try:
                files = zip_documents(
                    self.get("document.xml", dict(rcept_no=acc), raw=True, ttl=86400)
                )
                # Main document is usually the largest XML; other attachments remain a disclosed gap.
                _, data = max(files, key=lambda item: len(item[1]))
                out["sources"] += excerpt_sources(
                    data,
                    symbol=symbol,
                    provider="DART",
                    title=row["report_nm"],
                    url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + acc,
                    filed=f"{acc[:4]}-{acc[4:6]}-{acc[6:8]}",
                    event_key="DART:" + acc,
                    limit=7,
                )
            except Exception as exc:
                out["warnings"].append(
                    symbol + " " + row["report_nm"] + " 본문: " + safe_error(exc)
                )
        out["warnings"].append(
            symbol
            + ": DART "
            + scope
            + " 단일 기준; 본문은 키워드 발췌, 주석·사업부 수치 완전 정규화 제외."
        )
        return out


def safe_error(exc):
    return str(exc) if isinstance(exc, OfficialError) else type(exc).__name__


def recent_records(records):
    """Retain candidates before testing their comparability and uniqueness."""
    grouped = defaultdict(list)
    for row in records:
        key = tuple(row[k] for k in ("symbol", "provider", "metric", "basis", "unit", "scope"))
        if row["basis"] == "ytd":
            # The report compares half-year and nine-month totals independently.
            days = (datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"])).days + 1
            key += (6 if 150 <= days <= 205 else 9 if 240 <= days <= 300 else 0,)
        grouped[key].append(row)
    selected = []
    for rows in grouped.values():
        rows.sort(key=lambda r: (r["end"], r["start"]), reverse=True)
        last = datetime.fromisoformat(rows[0]["end"])
        for index, row in enumerate(rows):
            gap = (last - datetime.fromisoformat(row["end"])).days
            if index < 3 or 357 <= gap <= 374 or (row["basis"] == "quarter" and 70 <= gap <= 110):
                selected.append(row)
    return selected


def _sec_declared_headers():
    ua = os.getenv('SEC_USER_AGENT', '').strip()
    if not re.search(r'[^\s@]+@[^\s@]+\.[^\s@]+', ua):
        raise OfficialError('SEC', 'SEC_USER_AGENT_REQUIRED')
    return {'User-Agent': ua, 'Accept-Encoding': 'identity'}


def _resolve_fund_cik(cache, symbol, cfg, headers):
    """Ticker -> registrant CIK for a fund, via SEC's own ticker files.

    company_tickers.json first (exchange-listed funds appear there),
    then company_tickers_mf.json (series/class registrations; rows
    are [cik, seriesId, classId, symbol]). A non-unique or absent
    mapping is an explicit failure, never a guessed CIK.
    """
    if cfg.get('cik'):
        return sec_cik(cfg['cik'])
    tickers = cache.get('https://www.sec.gov/files/company_tickers.json',
                        provider='SEC', headers=headers, ttl=86400)
    if isinstance(tickers, dict):
        matches = {sec_cik(row['cik_str']) for row in tickers.values()
                   if isinstance(row, dict)
                   and str(row.get('ticker', '')).upper() == symbol.upper()
                   and str(row.get('cik_str', '')).isdigit()}
        if len(matches) == 1:
            return matches.pop()
    mf = cache.get('https://www.sec.gov/files/company_tickers_mf.json',
                   provider='SEC', headers=headers, ttl=86400)
    rows = mf.get('data') if isinstance(mf, dict) else None
    if isinstance(rows, list):
        matches = {sec_cik(str(row[0])) for row in rows
                   if isinstance(row, (list, tuple)) and len(row) >= 4
                   and str(row[3]).upper() == symbol.upper()
                   and str(row[0]).isdigit()}
        if len(matches) == 1:
            return matches.pop()
    raise OfficialError('SEC', 'FUND_CIK_MAPPING_NOT_UNIQUE')


# Summary prospectus first (the document written for this series),
# then the annual shareholder report. A trust files for many series,
# so candidates are identity-checked against the ticker and scanned
# in bounded number until one actually names this fund.
_FUND_FORM_PRIORITY = ('497K', '497', '485BPOS', 'N-CSR', 'N-CSRS')


def _fund_document_identity(text, symbol, registrant_tickers=()):
    """True when a filing is this fund's document, not merely a
    document mentioning the ticker.

    A trust filing for another series can mention this ticker in a
    comparison or holdings table, so a bare word match is not
    identity.  Accepted: an explicit ticker label on the cover
    (``Ticker: VOO``, ``NYSE Arca: VOO``), a single-ticker
    registrant whose document names the ticker, or the ticker
    recurring throughout the document as its subject."""
    ticker = re.escape(symbol)
    if re.search(r'(?i)ticker(?:\s+symbol)?\s*[:\-]?\s*' + ticker + r'\b', text):
        return True
    if re.search(r'(?i)\b(?:NYSE(?:\s+Arca)?|NASDAQ|Cboe(?:\s+BZX)?)\s*[:\-]\s*'
                 + ticker + r'\b', text):
        return True
    occurrences = len(re.findall(r'\b' + ticker + r'\b', text))
    if registrant_tickers == [symbol.upper()] and occurrences:
        return True
    return occurrences >= 5


def _sec_dynamic_fund_sources(cache, symbol, cfg):
    """Latest identity-checked SEC fund document for any U.S. fund.

    Generalises the two hard-coded SCHD/URA fallbacks: resolve the
    registrant, read its submissions, and excerpt the newest
    497K/497/485BPOS/N-CSR whose text names this ticker. Returns
    (sources, form, filed). Raises OfficialError when no channel
    step can be verified -- the caller keeps that as a gap warning.
    """
    headers = _sec_declared_headers()
    cik = _resolve_fund_cik(cache, symbol, cfg, headers)
    payload = cache.get(SEC_BASE + '/submissions/CIK' + cik + '.json',
                        provider='SEC', headers=headers, ttl=3600)
    if not isinstance(payload, dict) or \
            str(payload.get('cik', '')).lstrip('0') != str(int(cik)):
        raise OfficialError('SEC', 'SUBMISSIONS_CIK_MISMATCH')
    recent = payload.get('filings', {}).get('recent', {})
    candidates = []
    for i, form in enumerate(recent.get('form', [])):
        if form not in _FUND_FORM_PRIORITY:
            continue
        try:
            filed = recent['filingDate'][i]
            acc = recent['accessionNumber'][i]
            doc = recent['primaryDocument'][i]
            report_date = (recent.get('reportDate') or [None] * (i + 1))[i]
        except (KeyError, IndexError, TypeError):
            continue
        if (not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(filed))
                or filed > now()[:10]
                or not re.fullmatch(r'\d{10}-\d{2}-\d{6}', str(acc))
                or not doc or '..' in doc or doc.startswith('/')
                or not re.fullmatch(r'[\w.\-/]+', doc)):
            continue
        candidates.append({
            'form': form, 'filed': filed, 'accession': acc,
            'report_date': report_date if re.fullmatch(
                r'\d{4}-\d{2}-\d{2}', str(report_date or '')) else None,
            'url': ('https://www.sec.gov/Archives/edgar/data/' + str(int(cik))
                    + '/' + acc.replace('-', '') + '/' + quote(doc, safe='/')),
        })
    # Newest first within each form priority.
    ordered = []
    for form in _FUND_FORM_PRIORITY:
        ordered.extend(sorted((row for row in candidates if row['form'] == form),
                              key=lambda row: (row['filed'], row['accession']),
                              reverse=True))
    registrant_tickers = [str(t).upper() for t in payload.get('tickers') or []
                          if isinstance(t, str)]
    # Bounded scan: at most six candidate documents under one time
    # budget, so a many-series trust cannot stretch collection by
    # downloading filing after filing.
    deadline = time.monotonic() + 60.0
    for row in ordered[:6]:
        if time.monotonic() >= deadline:
            raise OfficialError('SEC', 'FUND_DOCUMENT_TIME_BUDGET')
        raw = cache.get(row['url'], provider='SEC', headers=headers,
                        raw=True, ttl=86400)
        if not isinstance(raw, (bytes, bytearray)):
            continue
        text = document_text(bytes(raw))
        if not _fund_document_identity(text, symbol, registrant_tickers):
            continue  # another series of the same trust
        document_date = row['report_date'] or row['filed']
        sources = excerpt_sources(
            bytes(raw), symbol=symbol, provider='SEC',
            title=f"{symbol} SEC {row['form']} 상품문서", url=row['url'],
            filed=row['filed'], event_key='SEC:' + row['accession'],
            limit=6, topics=FUND_TOPICS)
        if not sources:
            continue
        for source in sources:
            source['document_date'] = document_date
            source['content_scope'] += (
                f"; SEC EDGAR 동적 조회 최신 {row['form']}; 제출일 {row['filed']}; "
                f"문서 기준일 {document_date}; 현재 편입비중 자료가 아님")
        return sources, row['form'], row['filed']
    raise OfficialError('SEC', 'FUND_DOCUMENT_NOT_FOUND')


def _hardcoded_fund_sources(cache, symbol, fallback):
    """The identity-verified hard-coded 497K for SCHD/URA."""
    headers = _sec_declared_headers()
    raw = cache.get(fallback['url'], provider='SEC', headers=headers,
                    raw=True, ttl=86400)
    if not isinstance(raw, (bytes, bytearray)):
        raise OfficialError('SEC', 'INVALID_RESPONSE')
    text = document_text(bytes(raw))
    normalized = re.sub(r'\s+', ' ', text).casefold()
    if fallback['identity'].casefold() not in normalized or \
            not re.search(r'\b' + re.escape(symbol) + r'\b', text):
        raise OfficialError('SEC', 'FUND_DOCUMENT_IDENTITY_MISMATCH')
    sources = excerpt_sources(
        bytes(raw), symbol=symbol, provider='SEC', title=fallback['title'],
        url=fallback['url'], filed=fallback['filed'],
        event_key='SEC-DOC:' + fallback['url'], limit=6, topics=FUND_TOPICS)
    for source in sources:
        source['document_date'] = fallback['document_date']
        source['content_scope'] += ('; 대체 투자설명서 기준일 '
                                    + fallback['document_date']
                                    + '; 현재 편입비중 자료가 아님')
    return sources


def collect_official(snapshot, config):
    settings = config.get("research", {})
    instruments = config.get("instruments", {})
    cache = PublicCache(settings.get("cache_dir"))
    dossiers = {}
    sources = []
    warnings = []
    # Sequential official requests keep a single fair-access owner and predictable memory.
    for p in snapshot["positions"]:
        symbol = p["symbol"]
        cfg = dict(instruments.get(symbol, {}))
        manual_type = p.get("asset_type") if snapshot.get("holdings_source") == "manual" else None
        asset_type = "fund" if symbol in FUNDS or cfg.get("asset_type") == "fund" else (
            manual_type if manual_type in ("fund", "company") else cfg.get("asset_type", "company"))
        documents = cfg.get('documents') if 'documents' in cfg else FUND_DOCUMENTS.get(symbol, [])
        # Opt-out semantics (restored): an explicit ``documents: []``
        # or ``skip_official_documents: true`` disables only the
        # *automatic* product-document channel (SEC EDGAR dynamic /
        # hard-coded prospectus).  User-specified documents are
        # always attempted.  Removing the ``documents`` key entirely
        # re-enables the automatic channel.  An opt-out is the
        # user's choice, disclosed informationally, not a gap.
        auto_documents_opt_out = bool(
            cfg.get('skip_official_documents')
            or ('documents' in cfg and not cfg.get('documents')))
        out = {"sources": [], "records": [], "warnings": [], "filings": []}
        print("  - 공식 자료 수집:", symbol, flush=True)
        try:
            if asset_type == "fund":
                if cfg.get('skip_official_documents'):
                    note = ": ETF/펀드 경로; 기업 재무비율 미적용. 상품 공식문서 수집을 설정에서 건너뜀."
                elif 'documents' in cfg and not cfg.get('documents'):
                    note = (": ETF/펀드 경로; 기업 재무비율 미적용. "
                            "documents: [] 설정으로 상품 공식문서 자동 수집을 끔 (opt-out).")
                else:
                    note = ": ETF/펀드 경로; 기업 재무비율 미적용. 공식 상품문서 수집 시도."
                out["warnings"].append(symbol + note)
            elif p["market"] in ("KOSPI", "KOSDAQ"):
                out = DART(cache).collect(symbol, cfg)
            elif p["market"] in ("NASDAQ", "NYSE", "AMEX"):
                out = SEC(cache).collect(symbol, cfg)
            else:
                out["warnings"].append(symbol + ": 공식 공시 시장 매핑 미지원")
        except Exception as exc:
            out["warnings"].append(symbol + " 공식자료: " + safe_error(exc))
        # Product/IR documents through a channel chain per document:
        # primary URL -> alternate_urls (same document, another host
        # or path, for 403/429 bot blocks) -> for funds, SEC EDGAR.
        # A failure that a later channel covers is recorded on the
        # evidence (fallback_reason) with one informational note,
        # not left as an unresolved gap; only all-channel failures
        # reach out["warnings"].
        doc_failures = []
        for doc in (documents or [])[:3]:
            # alternate_urls capped: an unbounded list would sum a
            # full timeout per URL into collection latency.
            urls = [doc.get("url")] + list(doc.get("alternate_urls") or [])[:2]
            failures_before = len(doc_failures)
            obtained = []
            for url in urls:
                try:
                    u = urlsplit(str(url))
                    if u.scheme != "https" or not u.hostname or u.username or u.password:
                        raise ValueError("document URL")
                    obtained = excerpt_sources(
                        cache.get(url, provider="IR", raw=True, ttl=86400),
                        symbol=symbol,
                        provider="사용자 지정 공식문서",
                        title=doc.get("title", "공식 자료"),
                        url=url,
                        filed=doc.get("filed"),
                        event_key="IR:" + url,
                        limit=6,
                        topics=FUND_TOPICS if asset_type == 'fund' else None,
                    )
                    if not obtained:
                        raise OfficialError("IR", "NO_EXCERPTS")
                    break
                except Exception as exc:
                    doc_failures.append(
                        symbol + " 추가 공식문서: " + safe_error(exc))
                    obtained = []
            if obtained:
                # Only this document's earlier-URL failures are
                # resolved by its alternate; another document's
                # all-channel failure stays a visible gap.
                own_failures = doc_failures[failures_before:]
                if own_failures:
                    reason = ' · '.join(own_failures)
                    for source in obtained:
                        source['fallback_reason'] = reason
                        source['content_scope'] += ' · 대체 경로: ' + reason
                    out["warnings"].append(
                        symbol + ": 대체 채널 확보 · 공식문서 대체 URL")
                    del doc_failures[failures_before:]
                out["sources"] += obtained
        if asset_type == 'fund' and not out['sources'] \
                and not auto_documents_opt_out:
            # An independently hosted SEC filing can remain
            # available when a product site blocks bots (403/429).
            # The identity-verified hard-coded document goes
            # first while it is within its annual update cycle;
            # past that, or for every other fund, the dynamic
            # EDGAR lookup finds the latest filing. Expired-cache
            # stale fallback inside PublicCache stays explicit
            # (its warning is drained below and remains a gap).
            fallback = FUND_FALLBACK_DOCUMENTS.get(symbol)
            channels = []
            if fallback:
                try:
                    age = (datetime.now(timezone.utc).date()
                           - datetime.fromisoformat(
                               fallback['document_date']).date()).days
                except ValueError:
                    age = 10 ** 9
                hardcoded = ('SEC 하드코딩 투자설명서',
                             lambda: _hardcoded_fund_sources(
                                 cache, symbol, fallback))
                dynamic = ('SEC EDGAR 동적 조회',
                           lambda: _sec_dynamic_fund_sources(
                               cache, symbol, cfg)[0])
                channels = ([hardcoded, dynamic] if age <= 400
                            else [dynamic, hardcoded])
            else:
                channels = [('SEC EDGAR 동적 조회',
                             lambda: _sec_dynamic_fund_sources(
                                 cache, symbol, cfg)[0])]
            for channel, fetch in channels:
                try:
                    extra = fetch()
                    if not extra:
                        raise OfficialError('SEC', 'NO_EXCERPTS')
                except Exception as exc:
                    doc_failures.append(
                        symbol + ' 대체 상품문서: ' + safe_error(exc))
                    continue
                if doc_failures:
                    reason = ' · '.join(doc_failures)
                    for source in extra:
                        source['fallback_reason'] = reason
                        source['content_scope'] += ' · 대체 경로: ' + reason
                    doc_failures = []
                out['sources'].extend(extra)
                out['warnings'].append(
                    symbol + ': 대체 채널 확보 · ' + channel
                    + ' (문서 기준일은 각 근거에 표시)')
                break
            if not out['sources'] and doc_failures and all(
                    'SEC_USER_AGENT_REQUIRED' in failure
                    for failure in doc_failures):
                # No SEC identity configured: the automatic channel
                # is optional (like the FRED key), so its skip is an
                # informational disclosure, not a gap.  A configured
                # document that also failed keeps the gap above.
                doc_failures = []
                out["warnings"].append(
                    symbol + ": SEC_USER_AGENT 미설정으로 SEC 상품문서 "
                    "동적 조회를 생략했습니다. 상품문서는 수집되지 않았습니다.")
        out["warnings"].extend(doc_failures)
        drain = getattr(cache, "drain_fallback_warnings", None)
        drained = drain() if callable(drain) else None
        if isinstance(drained, list):
            out["warnings"] += drained
        rows, notes = deduplicate_records(out["records"])
        out["warnings"] += notes
        rows = recent_records(rows)
        out["sources"] += financial_evidence(rows, symbol, out.get("cik"))
        metrics, calcs = compute_metrics(rows, symbol, out["warnings"])
        out["sources"] += calcs
        out["sources"] += financial_summaries(rows, symbol)
        if not rows and asset_type == "company":
            out["warnings"].append(
                symbol + ": 정규화 가능한 공식 재무값 없음; 뉴스로 재무 수치 대체 금지"
            )
        dossiers[symbol] = {k: v for k, v in out.items() if k not in ("sources", "records")}
        dossiers[symbol].update(
            symbol=symbol,
            asset_type=asset_type,
            sector=cfg.get("sector", "fund" if asset_type == "fund" else "general"),
            questions=cfg.get("questions", []),
            records=rows,
            metrics=metrics,
            source_ids=[s["id"] for s in out["sources"]],
        )
        sources += out["sources"]
        warnings += out["warnings"]
    return {"sources": sources, "warnings": list(dict.fromkeys(warnings)), "dossiers": dossiers}
