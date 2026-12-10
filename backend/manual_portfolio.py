"""A private, manually entered portfolio in the same units as a broker snapshot."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from broker import value_snapshot
from common import age_seconds, now, write_private
from holdings_cache import read_snapshot_file, snapshot_digest
import re

Amount = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=10, allow_inf_nan=False)]
Market = Literal['KOSPI', 'KOSDAQ', 'NASDAQ', 'NYSE', 'AMEX']


class ManualPosition(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    symbol: str = Field(min_length=1, max_length=24)
    name: str = Field(default='', max_length=120)
    market: Market
    asset_type: Literal['auto', 'company', 'fund'] = 'auto'
    quantity: Amount
    price: Amount

    @field_validator('symbol')
    @classmethod
    def uppercase(cls, value):
        return value.upper()

    @model_validator(mode='after')
    def check_symbol(self):
        pattern = r'[0-9][A-Z0-9]{5}' if self.market in ('KOSPI', 'KOSDAQ') else r'[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*'
        if not re.fullmatch(pattern, self.symbol):
            raise ValueError('거래소에 맞는 종목 코드를 입력하세요. 국내 코드는 앞자리 0을 포함한 6자리입니다.')
        return self


class ManualInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    positions: list[ManualPosition] = Field(min_length=1, max_length=100)
    usd_krw: Amount | None = None
    quote_at: datetime | None = None

    @model_validator(mode='after')
    def validate_portfolio(self):
        if len({p.symbol for p in self.positions}) != len(self.positions):
            raise ValueError('같은 종목 코드는 한 행으로 합쳐 주세요.')
        if any(p.market not in ('KOSPI', 'KOSDAQ') for p in self.positions) and self.usd_krw is None:
            raise ValueError('미국 종목의 원화 평가를 위해 USD/KRW 환율을 입력하세요.')
        if self.quote_at and (self.quote_at.tzinfo is None or age_seconds(self.quote_at.isoformat()) < -300):
            raise ValueError('가격·환율 기준 시각은 시간대를 포함한 현재 또는 과거 시각이어야 합니다.')
        return self

    def snapshot(self):
        quote_at = self.quote_at.isoformat() if self.quote_at else None
        rows = []
        for p in self.positions:
            rows.append(dict(symbol=p.symbol, name=p.name or p.symbol, market=p.market, asset_type=p.asset_type,
                             currency='KRW' if p.market in ('KOSPI','KOSDAQ') else 'USD',
                             quantity=str(p.quantity), price=str(p.price), price_at=quote_at,
                             price_source='사용자 입력'))
        fx = None
        if any(p['currency'] == 'USD' for p in rows):
            fx = dict(midRate=str(self.usd_krw), validFrom=quote_at, source='사용자 입력')
        return dict(as_of=now(), holdings_source='manual', positions=rows, fx=fx,
                    scope='직접 입력한 보유 주식·ETF, 현금 제외')


def read_manual(directory):
    path = Path(directory) / 'manual' / 'portfolio.json'
    if not path.is_file():
        return None
    _, envelope = read_snapshot_file(path)
    if not envelope or envelope.get('version') != 2 or envelope['snapshot'].get('holdings_source') != 'manual':
        raise ValueError('수기 포트폴리오 파일 형식을 확인하세요.')
    return envelope


def save_manual(directory, form, previous):
    if form.revision != (previous['checksum'] if previous else None):
        raise FileExistsError('다른 화면에서 변경했습니다. 새로고침 후 다시 저장하세요.')
    raw = form.snapshot()
    if previous and all(previous['snapshot'].get(k) == v for k, v in raw.items() if k != 'as_of'):
        return previous
    value_snapshot(raw)
    envelope = dict(version=2, snapshot=raw, checksum=snapshot_digest(raw))
    write_private(Path(directory) / 'manual' / 'portfolio.json', envelope)
    return envelope


def edit_values(envelope):
    if not envelope:
        return dict(revision=None, positions=[], usd_krw=None, quote_at=None)
    raw = envelope['snapshot']
    return dict(revision=envelope['checksum'], usd_krw=(raw.get('fx') or {}).get('midRate'),
                quote_at=raw['positions'][0].get('price_at'), positions=[
                    {k:p[k] for k in ManualPosition.model_fields} for p in raw['positions']])
