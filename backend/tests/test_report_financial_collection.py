# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic financial-collection regressions. No portfolio or private data."""
import unittest
from unittest.mock import patch
from tests.test_research import sec_row
from financials import sec_records, deduplicate_records
from official_sources import SEC, excerpt_sources


def facts(cik, taxonomy, tags, currency='USD'):
    return {'cik': cik, 'facts': {taxonomy: {tag: {'units': {currency: rows}} for tag, rows in tags.items()}}}


class FinancialReportRegressions(unittest.TestCase):
    def test_periodic_form_supersedes_registration_across_tags(self):
        payload = facts(1, 'us-gaap', {
            'RevenueFromContractWithCustomerExcludingAssessedTax': [{**sec_row(value=80), 'form': 'S-1'}],
            'Revenues': [sec_row(value=120)],
        })
        rows, _ = sec_records(payload, 'TEST', cutoff='2026-12-30')
        self.assertEqual([(r['value'], r['form']) for r in rows], [('120', '10-Q')])

    def test_tagged_ifrs_6k_currency_form_priority_and_cutoff(self):
        interim = {**sec_row(value=101), 'form': '6-K'}
        prior = {**sec_row(value=80), 'form': 'F-1'}
        future = {**sec_row(value=999, filed='2027-01-01'), 'form': '6-K'}
        payload = facts(1, 'ifrs-full', {'Revenue': [interim, prior, future]}, 'EUR')
        rows, _ = sec_records(payload, 'TEST', 'EUR', cutoff='2026-12-30')
        self.assertEqual([(r['value'], r['form'], r['unit']) for r in rows], [('101', '6-K', 'EUR')])
        periodic = {**sec_row(value=110), 'form': '20-F'}
        payload = facts(1, 'ifrs-full', {'Revenue': [periodic, interim, prior]}, 'EUR')
        rows2, _ = sec_records(payload, 'TEST', 'EUR', cutoff='2026-12-30')
        merged, _ = deduplicate_records(rows + rows2)
        self.assertEqual([(r['value'], r['form']) for r in merged], [('110', '20-F')])
        self.assertFalse(sec_records(facts(1, 'us-gaap', {'Revenues':[interim]}), 'TEST', cutoff='2026-12-30')[0])

    @patch.dict('os.environ', {'SEC_USER_AGENT':'Fixture fixture@example.com'})
    def test_issuer_currency_and_earnings_exhibit_not_latest_notice(self):
        class FixtureCache:
            def __init__(self): self.calls = []
            def get(self, url, **kwargs):
                self.calls.append(url)
                if url.endswith('company_tickers.json'):
                    return {'0': {'ticker':'FIXTURE', 'cik_str':2113060}}
                if '/companyfacts/' in url:
                    return facts(2113060, 'ifrs-full', {'Revenue':[{**sec_row(), 'form':'6-K'}]}, 'EUR')
                if '/submissions/' in url:
                    return {'cik':2113060, 'filings':{'recent':{
                        'form':['6-K','6-K','6-K','F-1'],
                        'filingDate':['2026-12-22','2026-12-21','2026-11-05','2026-08-03'],
                        'accessionNumber':[f'0002113060-26-{i:06}' for i in (4,3,2,1)],
                        'primaryDocument':['primary.htm']*4}}}
                if url.endswith('/index.json'):
                    return {'directory': {'item':[{'name':'dtestdex991.htm'}]}}
                if url.endswith('dtestdex991.htm') and '/000211306026000002/' in url:
                    return b'<p>Interim report: financial results. Cash and cash equivalents and cash flows are disclosed in this synthetic test statement.</p>'
                return b'<p>Shareholder calendar and scheduled meeting notice. Administrative disclosure only, no synthetic financial data.</p>'
        cache = FixtureCache()
        result = SEC(cache).collect('FIXTURE', {})
        self.assertEqual(result['records'][0]['unit'], 'EUR')
        sources = [s for s in result['sources'] if '실적 Exhibit 99' in s['title']]
        self.assertTrue(sources)
        self.assertTrue(all('/000211306026000002/' in s['url'] for s in sources))
        self.assertTrue(all(s['kind']=='filing_excerpt' for s in sources))
        explicit = SEC(FixtureCache()).collect('FIXTURE', {'reporting_currency':'USD'})
        self.assertFalse(explicit['records'])

    def test_event_summary_survives_topic_budget(self):
        raw = (b'<p>Item 2.01 Completion of Acquisition</p><p>The fictional issuer completed an acquisition pursuant to an agreement signed earlier this year. Total consideration was disclosed in the attached document.</p>'
               + b'<p>Risk factor competition uncertainty pricing margin debt liquidity revenue ' * 20 + b'</p>')
        sources = excerpt_sources(raw, symbol='FIXTURE', provider='SEC', title='8-K', url='https://www.sec.gov/example', filed='2026-12-20', event_key='SEC:fixture', limit=1)
        self.assertIn('event_summary', sources[0]['title'])
        self.assertIn('completed an acquisition', sources[0]['content'])

    def test_multiple_material_items_prioritize_acquisition_and_preserve_offsets(self):
        from official_sources import document_text
        raw = (b'<p>Item 2.01 Completion of Acquisition</p><p>The fictional issuer completed an acquisition pursuant to an agreement signed earlier this year. Total consideration was disclosed in the attached document.</p>'
               b'<p>Item 2.03 Creation of a Direct Financial Obligation</p><p>The fictional issuer entered a separate financing agreement. The obligation and applicable terms are addressed in further details in the attached document.</p>'
               b'<p>Item 7.01 Regulation FD Disclosure</p><p>The issuer separately issued a presentation regarding the transaction and additional details in the supplemental material.</p>')
        kwargs = dict(symbol='FIXTURE', provider='SEC', title='8-K', url='https://www.sec.gov/example', filed='2026-12-20', event_key='SEC:fixture')
        sources = excerpt_sources(raw, **kwargs, limit=2)
        self.assertIn('completed an acquisition', sources[0]['content'])
        self.assertIn('separate financing agreement', sources[1]['content'])
        self.assertTrue(all(s['kind']=='filing_excerpt' for s in sources))
        normalized = document_text(raw)
        for src in sources:
            self.assertEqual(' '.join(normalized[src['excerpt_start']:src['excerpt_end']].split()), src['content'])

    def test_strict_iqm_table_parser_and_provenance(self):
        from sec_ifrs_interim import iqm_interim_records
        from financials import financial_evidence, compute_metrics
        import json
        def tr(*cells):
            return '<tr>' + ''.join('<td>'+c+'</td>' for c in cells) + '</tr>'
        def table(heading, *rows):
            return '<p>'+heading+'</p><table>'+''.join(rows)+'</table>'
        raw = (table('Unaudited interim condensed consolidated statement of loss',
            tr('', 'For the three months ended September 30,', '', 'For the nine months ended September 30,'),
            tr('in EUR thousand','2026','2025','2026','2025'),
            tr('Revenue from contracts with customers','10','8','25','20'),
            tr('Gross profit','5','4','12','10'),
            tr('Operating loss','(6',')','(5',')','(16',')','(12',')'),
            tr('Loss for the period','(7)', '(6)', '(17)', '(13)')) +
            table('Interim condensed consolidated statement of financial position',
            tr('', 'Unaudited', ''), tr('in EUR thousand','September 30, 2026','December 31, 2025'),
            tr('Total assets','100','80'),tr('Total liabilities','30','20'),tr('Total equity','70','60'),
            tr('Cash and cash equivalents','50','40')) +
            table('Unaudited interim condensed consolidated statement of cashflows',
            tr('', 'For the nine months ended September 30,'), tr('in EUR thousand','2026','2025'),
            tr('Cashflow from operating activities','(18)', '(15)'),
            tr('Purchases of property, plant and equipment','(5',')','(4',')'))).encode()
        row = {'form':'6-K','accession':'0002113060-26-000001','filed':'2026-11-05'}
        url = 'https://www.sec.gov/Archives/edgar/data/2113060/000211306026000001/ex99.htm'
        args = dict(symbol='FIXTURE',cik='0002113060',row=row,url=url,currency='EUR')
        records = iqm_interim_records(raw, **args)
        by_key = {(r['metric'],r['start'],r['end']):r for r in records}
        self.assertEqual(by_key[('revenue','2026-07-01','2026-09-30')]['value'],'10000')
        self.assertEqual(by_key[('revenue','2025-01-01','2025-09-30')]['value'],'20000')
        self.assertEqual(by_key[('assets','','2025-12-31')]['value'],'80000')
        self.assertEqual(by_key[('ppe_purchases','2026-01-01','2026-09-30')]['value'],'5000')
        self.assertEqual(by_key[('operating_cashflow','2026-01-01','2026-09-30')]['value'],'-18000')
        sources = financial_evidence(records, 'FIXTURE', '2113060')
        self.assertTrue(all(s['url']==url and '공식 6-K' in s['content_scope'] for s in sources))
        self.assertTrue(all('source_row' in x for s in sources for x in json.loads(s['content'])['facts']))
        metrics,_=compute_metrics(records,'FIXTURE')
        self.assertTrue(any(m['name']=='fcf_ppe_proxy' and m['value']=='-23000.00' for m in metrics))
        self.assertFalse(iqm_interim_records(raw.replace(b'in EUR thousand', b'in USD million'), **args))
        bad=iqm_interim_records(raw.replace(b'For the three months ended September 30,',b'For the nine months ended September 30,'),**args)
        self.assertFalse(any(r['metric']=='revenue' for r in bad))
        self.assertFalse(iqm_interim_records(raw, **{**args,'cik':'0000000001'}))
        bad=iqm_interim_records(raw.replace(b'<td>10</td><td>8</td>', b'<td>10</td><td></td>'),**args)
        self.assertFalse(any(r['metric']=='revenue' for r in bad))

    def test_nonpositive_cash_conversion_without_numerator_is_not_applicable(self):
        from tests.test_research import record
        from financials import compute_metrics
        for value in ('0','-20','20'):
            notes=[]
            compute_metrics([record(metric='net_income',value=value)],'FIXTURE',notes)
            cash=[n for n in notes if '영업현금흐름/순이익' in n]
            self.assertEqual(len(cash),1)
            self.assertEqual('분모가 양수가 아니어서' in cash[0], value!='20')

    def test_document_type_lookup_nonstandard_filename_and_untrusted_path(self):
        from official_sources import sec_earnings_exhibit_names
        raw = (b'<table><tr><td>2</td><td>Earnings press release</td><td>quarterresults.htm</td><td>EX-99.1</td><td>100</td></tr>'
               b'<tr><td>3</td><td>Bad</td><td>../outside.htm</td><td>EX-99.2</td><td>100</td></tr>'
               b'<tr><td>4</td><td>Not earnings</td><td>notfinancial.htm</td><td>EX-10.1</td><td>200</td></tr></table>')
        self.assertEqual(sec_earnings_exhibit_names(raw, {'quarterresults.htm','../outside.htm','notfinancial.htm'}),['quarterresults.htm'])
        self.assertEqual(sec_earnings_exhibit_names(raw, {'notfinancial.htm'}),[])

    def test_gross_margin_from_exact_same_filing_only(self):
        from tests.test_research import record
        from financials import compute_metrics
        r = record(metric='revenue', value='100'); r['tag']='us-gaap:Revenues'
        c = record(metric='cost_of_revenue',value='65'); c['tag']='us-gaap:CostOfRevenue'
        for update, expected in [({},True),({'accession':'0000000001-26-000002'},False),({'value':'-10'},False),({'start':'2026-01-02'},False)]:
            warnings=[]
            metrics,_=compute_metrics([r,{**c,**update}], 'TEST', warnings)
            gm=[m for m in metrics if m['name']=='gross_margin']
            self.assertEqual(bool(gm),expected)
            if expected:
                self.assertEqual(gm[0]['value'],'35.00')
                self.assertEqual(gm[0]['formula'],'(revenue-cost_of_revenue)/revenue*100')
                self.assertFalse(any('매출총이익률 미계산' in w for w in warnings))
