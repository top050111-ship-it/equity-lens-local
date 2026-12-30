# SPDX-License-Identifier: AGPL-3.0-or-later
"""Narrow issuer-specific SEC interim statement table fallback.
No values, years or accession numbers are hard-coded; unknown layouts fail closed.
"""
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
import re


class _Tables(HTMLParser):
    """Collect cells without losing parentheses in separate spacer cells."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.outside = []
        self.tables = []
        self.rows = None
        self.row = None
        self.cell = None
        self.bad = False

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.depth += 1
            if self.depth == 1:
                self.rows, self.bad = [], False
                self.context = ' '.join(' '.join(self.outside).split())[-400:]
            else:
                self.bad = True
        elif self.depth == 1 and tag == 'tr':
            self.row = []
        elif self.depth == 1 and tag in ('td', 'th') and self.row is not None:
            if dict(attrs).get('rowspan', '1') != '1':
                self.bad = True
            self.cell = []
        if tag in ('br', 'p', 'div') and self.cell is not None:
            self.cell.append(' ')

    def handle_endtag(self, tag):
        if self.depth == 1 and tag in ('td', 'th') and self.cell is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell = None
        elif self.depth == 1 and tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == 'table' and self.depth:
            if self.depth == 1:
                if not self.bad:
                    self.tables.append((self.context, self.rows))
                self.outside = []
                self.row = self.cell = None
            self.depth -= 1

    def handle_data(self, data):
        if not self.depth:
            self.outside.append(data)
        elif self.depth == 1 and self.cell is not None:
            self.cell.append(data)


def _compact(row):
    return [' '.join(c.split()) for c in row if c.strip()]


def _amounts(cells, count):
    # Strict displayed thousands of euros. A dash is missing, not zero.
    tokens = []
    for c in cells:
        if c == ')' and tokens and tokens[-1].startswith('(') and not tokens[-1].endswith(')'):
            tokens[-1] += ')'
        elif c == '(':
            tokens.append(c)
        elif tokens and tokens[-1] == '(':
            tokens[-1] += c
        else:
            tokens.append(c)
    if len(tokens) != count:
        return None
    values = []
    for c in tokens:
        if c in ('-', '–', '—'):
            values.append(None)
            continue
        if not re.fullmatch(r'\(?-?(?:\d{1,3}(?:,\d{3})+|\d+)\)?', c) or c.startswith('(') != c.endswith(')') or c.startswith('(-'):
            return None
        val = Decimal(c.strip('()').replace(',', '')) * 1000
        values.append(-val if c.startswith('(') else val)
    return values


_HEADINGS = {
    'loss': 'unaudited interim condensed consolidated statement of loss',
    'balance': 'interim condensed consolidated statement of financial position',
    'cashflow': 'unaudited interim condensed consolidated statement of cashflows',
}
_LABELS = {
    'loss': {'revenue from contracts with customers':'revenue', 'gross profit':'gross_profit',
             'operating loss':'operating_income', 'loss for the period':'net_income'},
    'balance': {'cash and cash equivalents':'cash','total current assets':'current_assets',
                'total assets':'assets','total equity':'equity','total liabilities':'liabilities',
                'total current liabilities':'current_liabilities','inventories':'inventory'},
    'cashflow': {'cashflow from operating activities':'operating_cashflow',
                 'purchases of property, plant and equipment':'ppe_purchases'},
}


def _periods(kind, rows, filed):
    # Explicit full period/header patterns matching this issuer's Q3 release.
    compact = [_compact(r) for r in rows[:8]]
    headers = [(i, r) for i, r in enumerate(compact) if r and r[0].casefold() == 'in eur thousand']
    if len(headers) != 1:
        return None
    i, header = headers[0]
    cells = header[1:]
    if kind == 'balance':
        if len(cells) != 2:
            return None
        # Current Sep 30, prior Dec 31, both explicitly printed.
        matches = [re.fullmatch(r'(September 30|December 31),? (\d{4})', c, re.I) for c in cells]
        if not all(matches) or matches[0][1].lower() != 'september 30' or matches[1][1].lower() != 'december 31':
            return None
        yr, prior = (int(m[2]) for m in matches)
        if prior != yr - 1:
            return None
        periods = [('', f'{yr}-09-30','instant'), ('', f'{prior}-12-31','instant')]
    else:
        if i == 0 or not all(re.fullmatch(r'\d{4}', c) for c in cells):
            return None
        labels = [c.casefold().rstrip(',') for c in compact[i-1]]
        years = [int(c) for c in cells]
        if kind == 'loss':
            if labels != ['for the three months ended september 30', 'for the nine months ended september 30'] or len(years) != 4:
                return None
            yr, prior, yr2, prior2 = years
            if yr != yr2 or prior != prior2 or prior != yr - 1:
                return None
            periods = [(f'{yr}-07-01', f'{yr}-09-30','quarter'), (f'{prior}-07-01', f'{prior}-09-30','quarter'),
                       (f'{yr}-01-01', f'{yr}-09-30','ytd'), (f'{prior}-01-01', f'{prior}-09-30','ytd')]
        else:
            if labels != ['for the nine months ended september 30'] or len(years) != 2:
                return None
            yr, prior = years
            if prior != yr - 1:
                return None
            periods = [(f'{yr}-01-01', f'{yr}-09-30','ytd'), (f'{prior}-01-01', f'{prior}-09-30','ytd')]
    if any(end > filed for _,end,_ in periods):
        return None
    return i, periods, ' | '.join(([' / '.join(compact[i-1])] if kind != 'balance' else []) + header)


def iqm_interim_records(raw, *, symbol, cik, row, url, currency):
    """Normalize exact IQM consolidated IFRS Q3 tables only, from its SEC 6-K.
    Missing, changed or contradictory tables are excluded, never imputed.
    """
    if cik != '0002113060' or row['form'] not in ('6-K','6-K/A') or currency != 'EUR':
        return []
    acc = row['accession']
    if not re.fullmatch(r'https://www\.sec\.gov/Archives/edgar/data/2113060/' + re.escape(acc.replace('-', '')) + r'/[\w.-]+\.html?', url):
        return []
    try:
        parser = _Tables()
        parser.feed(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return []
    if parser.depth:
        return []
    found = {}
    for context, rows in parser.tables:
        kinds = [k for k, h in _HEADINGS.items() if context.casefold().endswith(h)]
        if len(kinds) != 1:
            continue
        kind = kinds[0]
        if kind in found:
            # Multiple candidate tables cannot be silently resolved.
            found[kind] = []
            continue
        parsed = _periods(kind, rows, row['filed'])
        if not parsed:
            found[kind] = []
            continue
        i, periods, header = parsed
        normalized = {}
        invalid = set()
        for raw_row in rows[i+1:]:
            cells = _compact(raw_row)
            if not cells or cells[0].casefold() not in _LABELS[kind]:
                continue
            label = cells[0].casefold(); metric = _LABELS[kind][label]
            if metric in normalized:
                invalid.add(metric)
                continue
            amounts = _amounts(cells[1:], len(periods))
            if amounts is None:
                invalid.add(metric)
                continue
            normalized[metric] = []
            for (start,end,basis), value in zip(periods, amounts):
                if value is None or (metric == 'ppe_purchases' and value > 0):
                    continue
                amount = -value if metric == 'ppe_purchases' else value
                normalized[metric].append(dict(symbol=symbol,metric=metric,value=str(amount),unit='EUR',
                    start=start,end=end,basis=basis,scope='consolidated',tag='sec-ifrs-table:'+label,
                    filed=row['filed'],accession=acc,provider='SEC',form=row['form'],registration_statement=False,
                    source_url=url,source_row=' | '.join(cells),source_header=header,
                    source_kind='official_interim_table',cik=str(int(cik))))
        found[kind] = [r for metric, records in normalized.items() if metric not in invalid for r in records]
    return [r for records in found.values() for r in records]
