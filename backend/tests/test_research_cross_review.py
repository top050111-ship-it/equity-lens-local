# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Use frozen filings and fixed model decisions to test evidence alignment."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from agents import Finding, Model, finding_review_digest
from deep_research import Insight, as_finding, run_deep_research
from evidence_grounding import observation_choices
from research_cross_review import cross_review
from research_render import render_deep_report
from tests.test_research import FixtureModel


class PilotModel(Model):
    """Exercise the real observation restoration and review gates offline."""

    def __init__(self):
        self.backend = 'ollama'
        self.telemetry = []
        self.calls = []

    def _generate_compact(self, system, payload, output_type, role, schema):
        self.calls.append(role)
        if role == 'macro':
            return output_type(findings=[dict(observation_id='O0',
                interpretation='금리가 높게 유지되면 미래 현금흐름의 할인 부담이 커질 수 있다.',
                counterpoint='성장 기대가 개선되면 영향을 줄일 수 있다.')])
        if role == 'issuer_research':
            choice = next(c for c in payload['observation_choices'] if c['evidence_id'] == 'E06a795f2104a')
            return output_type(insights=[dict(topic='growth', observation_ids=[choice['observation_id']],
                interpretation='매출이 유지된다면 현금 회수 여부를 함께 살펴야 한다.',
                mechanism='매출채권 회수에 따라 현금 유입이 달라질 수 있다.',
                countercase='회수가 지연되면 현금 유입도 늦어질 수 있다.', impact='uncertain')])
        if role == 'synthesis':
            groups = payload['source_groups']
            return output_type(findings=[dict(company_evidence_id=groups['portfolio'][0],
                macro_evidence_id=groups['macro'][0], horizon='medium',
                mechanism='금리가 높게 유지되면 매출이 이어져도 미래 현금흐름의 할인 부담이 커질 수 있다.',
                counterpoint='이익 개선이 할인 부담을 상쇄할 수 있다.')])
        raise AssertionError(role)

    def review(self, role, payload):
        self.calls.append(role + '_review')
        return FixtureModel().review(role, payload)


class CrossReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[2] / 'examples/rklb_pilot.json'
        bundle = json.loads(path.read_text())
        cls.model = PilotModel()
        cls.snapshot = bundle['snapshot']
        cls.pilot = run_deep_research(cls.model, cls.snapshot, bundle['portfolio'], bundle['macro'])

    def setUp(self):
        self.report = deepcopy(self.pilot)
        deep = self.report['research_v2']
        self.company = deep['companies'][0]
        self.groups = deep['source_groups']
        self.macro = self.report['macro']
        self.sources = {s['id']: s for s in self.report['sources']}
        self.insight = self.company['insights'][0]
        self.link = self.company['macro_links'][0]
        self.left, self.right = self.link['evidence_ids']

    def compare(self):
        return cross_review(self.company, self.macro, self.groups, self.sources)

    def bind_issuer(self):
        finding = as_finding(Insight.model_validate(self.insight), self.company['symbol'])
        self.company['quality_audit'][0]['finding_digest'] = finding_review_digest(finding)

    def section(self):
        markdown = render_deep_report(self.report, self.snapshot)
        return markdown.split('### 재확인 조건')[1].split('<details>')[0]

    def test_reuses_only_published_observations_and_associated_checks(self):
        self.report['research_v2']['companies'][0]['diagnostic_draft'] = {'monitor': 'UNREVIEWED'}
        before = deepcopy(self.report)
        section = self.section()
        for text in ('종목 · 성장과 수요', '거시 · 미국 10년물 국채금리', '조건부 연결',
                     self.insight['countercase'], self.macro['report']['findings'][0]['counterpoint'],
                     self.link['counterpoint'], self.insight['monitor'], self.link['revisit_when'],
                     self.left, self.right, '같은 자료를 재사용'):
            self.assertIn(text, section)
        self.assertNotIn('UNREVIEWED', section)
        self.assertEqual(section.count(self.link['revisit_when']), 1)
        self.assertEqual(self.report, before)
        self.assertEqual(self.model.calls, ['macro', 'macro_review', 'issuer_research',
                                            'portfolio_review', 'synthesis', 'synthesis_review'])

    def test_wrong_company_shared_groups_or_missing_underlying_fact_do_not_match(self):
        self.sources[self.left]['symbols'] = ['RKLBX']
        self.assertEqual(self.compare(), [])
        self.sources[self.left]['symbols'] = ['RKLB']
        self.groups['portfolio'].append(self.right)
        self.assertEqual(self.compare(), [])
        self.groups['portfolio'].remove(self.right)
        self.sources.pop(self.sources[self.left]['input_evidence_ids'][0])
        self.assertEqual(self.compare(), [])

    def test_primary_filing_and_indicator_match_even_beside_an_unusable_link(self):
        filing = next(s for s in self.sources.values() if s['kind'] == 'filing_excerpt')
        observation = observation_choices([filing])[0]['text']
        self.link['claim'] = self.link['claim'].replace(self.insight['observation'], observation)
        self.insight['observation'] = observation
        self.insight['evidence_ids'] = [filing['id']]
        self.link['evidence_ids'][0] = filing['id']
        self.bind_issuer()
        entry = self.company['macro_audit'][0]
        entry['finding_digest'] = finding_review_digest(Finding.model_validate(self.link))
        for audit in (self.company['quality_audit'][0], entry):
            audit['quotes'][0].update(evidence_id=filing['id'], quote=filing['content'])
        # First source restores no observation because its excerpt is blank.
        other = next(s for s in self.sources.values()
                     if s['kind'] == 'filing_excerpt' and s['id'] != filing['id'])
        other['content'] = ' ' * 1000 + '후반부 자료'
        bad_link = dict(self.link, evidence_ids=[other['id'], self.right])
        bad_entry = deepcopy(entry)
        bad_entry['finding_digest'] = finding_review_digest(Finding.model_validate(bad_link))
        bad_entry['quotes'][0].update(evidence_id=other['id'], quote='후반부 자료')
        self.company['macro_links'].insert(0, bad_link)
        self.company['macro_audit'].insert(0, bad_entry)
        rows, = self.compare()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1][-1], [filing['id'], self.right])

    def test_exact_observations_are_required_even_with_the_same_ids(self):
        for row, key in [(self.insight, 'observation'), (self.link, 'claim'),
                         (self.macro['report']['findings'][0], 'claim')]:
            original = row[key]
            row[key] = original.replace('2025-', '2024-')
            self.assertEqual(self.compare(), [])
            row[key] = original
        self.link['claim'] = self.link['claim'].replace('[RKLB]', '[OTHER]')
        self.assertEqual(self.compare(), [])

    def test_only_body_citations_from_successful_reviews_qualify(self):
        for audit in (self.company['quality_audit'], self.company['macro_audit'], self.macro['quality_audit']):
            entry = audit[0]
            entry['accepted'] = False
            self.assertEqual(self.compare(), [])
            entry['accepted'] = True
            quote = entry['quotes'][0]
            original = dict(quote)
            quote.update(field='title', quote=self.sources[quote['evidence_id']]['title'])
            self.assertEqual(self.compare(), [])
            quote.update(field='content', quote='fabricated fragment')
            self.assertEqual(self.compare(), [])
            quote.update(original)
        self.company['macro_status'] = 'failed'
        self.assertEqual(self.compare(), [])

    def test_same_claim_and_citations_do_not_authorize_another_check_or_countercase(self):
        for item, keys in [(self.insight, ('countercase', 'monitor')),
                           (self.link, ('counterpoint', 'revisit_when')),
                           (self.macro['report']['findings'][0], ('counterpoint', 'revisit_when'))]:
            for key in keys:
                with self.subTest(key=key):
                    item[key] += ' 변경된 문장'
                    self.assertEqual(self.compare(), [])
                    item[key] = item[key].removesuffix(' 변경된 문장')
                    self.assertEqual(len(self.compare()), 1)

    def test_legacy_without_digest_only_keeps_individual_checks(self):
        for audit in (self.company['quality_audit'], self.company['macro_audit'], self.macro['quality_audit']):
            digest = audit[0].pop('finding_digest')
            section = self.section()
            self.assertNotIn('| 조건부 연결 |', section)
            self.assertIn('- ' + self.insight['monitor'], section)
            self.assertIn('- ' + self.link['revisit_when'], section)
            audit[0]['finding_digest'] = digest

    def test_counter_evidence_alone_does_not_pair_but_second_observation_can(self):
        other = self.sources['E6f8534e52ebe']
        original = self.insight['observation']
        self.insight['evidence_ids'].insert(0, other['id'])
        self.company['quality_audit'][0]['quotes'].append(
            dict(evidence_id=other['id'], field='content', quote=other['content']))
        self.insight['observation'] = observation_choices([other])[0]['text']
        self.bind_issuer()
        self.assertEqual(self.compare(), [])
        self.insight['observation'] += ' ' + original
        self.bind_issuer()
        self.assertEqual(len(self.compare()), 1)

    def test_individual_checks_survive_partial_and_older_reports(self):
        extra = dict(self.insight, monitor='다른 공시 확인', evidence_ids=['E6f8534e52ebe'])
        self.company['insights'].insert(0, extra)
        section = self.section()
        self.assertIn('조건부 연결', section)
        self.assertIn('- 다른 공시 확인', section)
        del self.report['research_v2']['source_groups']
        section = self.section()
        self.assertNotIn('| 조건부 연결 |', section)
        for text in (self.insight['monitor'], self.link['revisit_when'], extra['monitor']):
            self.assertIn('- ' + text, section)
