"""Prepared public SEC transport. Activation is independent of user key storage."""
from urllib.parse import urlsplit

from sqlalchemy import insert, select, text, update

from common import NetworkError, request
from .settings import email_address
from .store import PUBLIC_RATE, Store

SEC_MINIMUM_GAP_MS = 250


class FeedUnavailable(Exception):
    pass


class SecPublicTransport:
    def __init__(self, store: Store, contact: str, *, approved: bool = False, transport=request):
        self.store = store
        self.service_agent = "Equity Lens research " + email_address(contact)
        self.approved = approved
        self.transport = transport

    def get(self, url: str, *, raw: bool = False):
        if not self.approved:
            raise FeedUnavailable("sec_disabled")
        target = urlsplit(url)
        data_route = target.netloc == "data.sec.gov" and target.path.startswith(("/submissions/", "/api/xbrl/"))
        archive_route = target.netloc == "www.sec.gov" and target.path.startswith("/Archives/edgar/")
        if target.scheme != "https" or target.fragment or not (data_route or archive_route):
            raise FeedUnavailable("sec_unapproved_route")
        with self.store.transaction() as db:
            # Use database time so all worker processes share one request clock.
            current_ms = int(db.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp()) * 1000"
                if db.dialect.name == "postgresql" else "SELECT (julianday('now') - 2440587.5) * 86400000")))
            next_ms = db.scalar(select(PUBLIC_RATE.c.next_ms).where(PUBLIC_RATE.c.provider == "SEC"))
            if next_ms is not None and current_ms < next_ms:
                raise FeedUnavailable("sec_rate_limit")
            if next_ms is None:
                db.execute(insert(PUBLIC_RATE).values(provider="SEC", next_ms=current_ms + SEC_MINIMUM_GAP_MS))
            else:
                db.execute(update(PUBLIC_RATE).where(PUBLIC_RATE.c.provider == "SEC")
                           .values(next_ms=current_ms + SEC_MINIMUM_GAP_MS))
        try:
            return self.transport(url, headers={"User-Agent": self.service_agent, "Accept-Encoding": "identity"},
                                  attempts=1, timeout=8, raw=raw, max_bytes=2_000_000)
        except NetworkError as exc:
            # The process-wide provider gate rests SEC after a 429; surface
            # that as the same rate-limit outcome as the DB-backed clock.
            if exc.status == 429 or exc.category == "circuit_open":
                raise FeedUnavailable("sec_rate_limit") from None
            raise
