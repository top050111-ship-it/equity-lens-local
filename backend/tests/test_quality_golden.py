# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline golden baseline for report structure and gate quality.

The cases replay frozen/synthetic evidence through fixed model
decisions (no real model or network call) and pin the resulting
report skeleton: stage/quality counts, accepted vs rejected audits,
coverage, collection status, cross-review pairing and its diagnostic,
confidence distribution and reasons, source-nature labels, structural
errors, quote diagnostics and the rendered heading order.  A change
here means report structure or gate behaviour moved; update
tests/fixtures/quality_golden.json only after reviewing that move.

Regenerating the golden (deterministic, offline; run from backend/):

    python - <<'PY'
    import json
    from pathlib import Path
    from tests.test_quality_golden import run_cases
    path = Path('tests/fixtures/quality_golden.json')
    golden = json.loads(path.read_text())
    golden['cases'] = run_cases()  # keep the existing note verbatim
    path.write_text(json.dumps(golden, ensure_ascii=False, indent=2) + '\n')
    PY

Then review the fixture diff line by line -- regeneration records
whatever the code now does, so it is only correct after the move
itself has been judged intended -- and re-run this module.  Never
regenerate to make a red test green without that review.

Evidence IDs are content hashes, so the skeleton names cited sources
by provider/kind/title (and normalises the ID in source headings)
instead of pinning the hash: a hash-only change (e.g. a content
serialisation tweak) must not churn the golden, while a change in
which source a claim cites still shows up.

This is a regression baseline, not a model-quality verdict.  The
stored pilot comparison under examples/verification/pilot/ stays
보류 (held) until a human scores review.json against the sources;
these tests pin that honest state instead of upgrading it.
"""
import json
from pathlib import Path
import re
import unittest

from compare_models import assesses_improvement, quality_measures, score_review
from deep_research import run_deep_research
from research_cross_review import cross_review
from research_render import render_deep_report, source_nature
from tests.offline_fixtures import dart_bundle, dart_model, etf_bundle, etf_model
from tests.test_research import FixtureModel
from tests.test_research_cross_review import PilotModel

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = Path(__file__).resolve().parent / 'fixtures' / 'quality_golden.json'


class RejectingPilotModel(PilotModel):
    """Same fixed decisions, but every evidence review rejects."""

    def review(self, role, payload):
        self.calls.append(role + '_review')
        return FixtureModel(reject=True).review(role, payload)


def _source_ref(source):
    """Hash-free name for a cited source: provider/kind/title."""
    if not isinstance(source, dict):
        return 'unknown-source'
    return '{}|{}|{}'.format(source.get('provider'), source.get('kind'),
                             source.get('title'))


def _collection_skeleton(collection):
    if not isinstance(collection, dict):
        return None
    return {
        'status': collection.get('status'),
        'summary': collection.get('summary'),
        'sources': collection.get('sources'),
        'entries': [{
            'scope': entry.get('scope'),
            'symbol': entry.get('symbol'),
            'provider': entry.get('provider'),
            'status': entry.get('status'),
            'reason': entry.get('reason'),
            'sources': entry.get('sources'),
        } for entry in collection.get('entries', [])],
    }


def _confidence_skeleton(report, company):
    """Confidence distribution + audit reasons, per published surface.

    Insights carry no confidence of their own (the stage findings and
    macro links derived from them do), so those are what is pinned.
    """
    surfaces = {
        key: report[key]['report']['findings']
        for key in ('portfolio', 'macro', 'synthesis')
    }
    surfaces['macro_links'] = company.get('macro_links', [])
    audits = {
        'issuer': company.get('quality_audit', []),
        'macro_link': company.get('macro_audit', []),
        'macro': report['macro'].get('quality_audit', []),
    }
    return {
        'distribution': {
            name: {level: sum(1 for item in items
                               if item.get('confidence') == level)
                   for level in ('low', 'medium', 'high')}
            for name, items in surfaces.items()
        },
        'audit_reasons': {
            name: [entry.get('confidence_reason') for entry in entries
                   if entry.get('accepted')]
            for name, entries in audits.items()
        },
    }


def skeleton(report, snapshot):
    deep = report['research_v2']
    company = deep['companies'][0]
    sources = {s['id']: s for s in report['sources']}
    rows = cross_review(company, report['macro'],
                        deep.get('source_groups', {}), sources)
    markdown = render_deep_report(report, snapshot)
    measures = quality_measures(report)
    diagnostic = company.get('cross_review_diagnostic') or {}
    nature_counts = {}
    for source in report['sources']:
        label = source_nature(source)
        nature_counts[label] = nature_counts.get(label, 0) + 1
    return {
        'complete': report['complete'],
        'stage_status': {key: report[key]['status']
                         for key in ('portfolio', 'macro', 'synthesis')},
        'quality': deep['quality'],
        'collection_status': _collection_skeleton(
            report.get('collection_status')),
        'confidence': _confidence_skeleton(report, company),
        'source_natures': dict(sorted(nature_counts.items())),
        'company': {
            'symbol': company['symbol'],
            'asset_type': company.get('asset_type'),
            'status': company['status'],
            'macro_status': company['macro_status'],
            'topics': [i['topic'] for i in company['insights']],
            # Cited sources by provider/kind/title, not by hash ID.
            'insight_evidence': [[_source_ref(sources.get(eid))
                                  for eid in i['evidence_ids']]
                                 for i in company['insights']],
            'link_evidence': [[_source_ref(sources.get(eid))
                               for eid in f['evidence_ids']]
                              for f in company['macro_links']],
            'cited_source_natures': [
                [source_nature(sources.get(eid)) for eid in ids]
                for ids in ([i['evidence_ids'] for i in company['insights']]
                            + [f['evidence_ids']
                               for f in company['macro_links']])],
            'coverage': {row['topic']: row['status']
                         for row in company['coverage']},
            'audit_accepted': {
                'issuer': [a['accepted'] for a in company['quality_audit']],
                'macro_link': [a['accepted'] for a in company['macro_audit']],
                'macro': [a['accepted']
                          for a in report['macro'].get('quality_audit', [])],
            },
            'collection_status': [{
                'scope': entry.get('scope'),
                'provider': entry.get('provider'),
                'status': entry.get('status'),
                'reason': entry.get('reason'),
                'sources': entry.get('sources'),
            } for entry in company.get('collection_status', [])],
            'cross_review_diagnostic': {
                'status': diagnostic.get('status'),
                'comparison_count': diagnostic.get('comparison_count'),
                'checked_links': diagnostic.get('checked_links'),
                'rejected_reason_codes': [
                    entry.get('reason_code')
                    for entry in diagnostic.get('rejected', [])],
                'empty_reasons': diagnostic.get('empty_reasons', []),
            },
            'synthesis_selection_audit': [{
                'side': entry.get('side'),
                'selected': entry.get('selected'),
                'exclusion_reason': entry.get('exclusion_reason'),
            } for entry in company.get('synthesis_selection_audit', [])],
        },
        'cross_review_labels': [[cell[0] for cell in row] for row in rows],
        'structural_errors': measures['structural_errors'],
        'reviewed_items': measures['reviewed_items'],
        'accepted_items': measures['accepted_items'],
        'rejected_items': measures['rejected_items'],
        'observations': measures['observations'],
        # Source headings embed the evidence hash ID; normalise it so
        # only the heading text/order is pinned, not the hash.
        'headings': [
            re.sub(r'^### E[0-9a-z]+ · ', '### <evidence> · ', line)
            for line in markdown.splitlines() if line.startswith('#')],
    }


def run_cases():
    bundle = json.loads((ROOT / 'examples' / 'rklb_pilot.json').read_text())
    cases = {}
    report = run_deep_research(PilotModel(), bundle['snapshot'],
                               bundle['portfolio'], bundle['macro'])
    cases['rklb_pilot_fixed'] = skeleton(report, bundle['snapshot'])
    report = run_deep_research(RejectingPilotModel(), bundle['snapshot'],
                               bundle['portfolio'], bundle['macro'])
    cases['rklb_pilot_review_rejected'] = skeleton(report, bundle['snapshot'])
    for name, bundle_fn, model_fn in (('dart_synthetic', dart_bundle, dart_model),
                                      ('etf_synthetic', etf_bundle, etf_model)):
        snapshot, portfolio, macro = bundle_fn()
        report = run_deep_research(model_fn(), snapshot, portfolio, macro)
        cases[name] = skeleton(report, snapshot)
    return cases


class QualityGoldenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.golden = json.loads(GOLDEN.read_text())
        cls.cases = run_cases()

    def test_report_skeletons_match_the_golden_baseline(self):
        self.assertEqual(set(self.cases), set(self.golden['cases']))
        for name, expected in self.golden['cases'].items():
            with self.subTest(case=name):
                self.assertEqual(self.cases[name], expected)

    def test_golden_replay_is_deterministic(self):
        self.assertEqual(run_cases(), self.cases)

    def test_rejected_reviews_never_render_as_complete(self):
        rejected = self.cases['rklb_pilot_review_rejected']
        self.assertFalse(rejected['complete'])
        self.assertEqual(rejected['accepted_items'], 0)
        self.assertEqual(rejected['company']['topics'], [])
        self.assertEqual(rejected['cross_review_labels'], [])
        # The empty-insight section stays in the rendered structure.
        self.assertIn('### 검토를 통과한 투자 논점', rejected['headings'])
        # Collection itself succeeded; the cross-review diagnostic must
        # say why the table is empty instead of leaving a silent gap.
        self.assertEqual(rejected['collection_status']['status'], 'completed')
        diagnostic = rejected['company']['cross_review_diagnostic']
        self.assertEqual(diagnostic['status'], 'empty')
        self.assertEqual(diagnostic['rejected_reason_codes'], ['issuer_stage_not_ok'])
        self.assertTrue(diagnostic['empty_reasons'])

    def test_golden_baseline_does_not_claim_model_quality(self):
        self.assertIn('실제 모델 품질 판정이 아니다', self.golden['note'])
        self.assertIn('보류', self.golden['note'])


class PilotComparisonHoldTests(unittest.TestCase):
    """The stored pilot comparison must stay honestly held (보류)."""

    @classmethod
    def setUpClass(cls):
        pilot = ROOT / 'examples' / 'verification' / 'pilot'
        cls.comparison = json.loads((pilot / 'comparison.json').read_text())
        cls.review = json.loads((pilot / 'review.json').read_text())
        cls.markdown = (pilot / 'comparison.md').read_text()

    def test_six_symbol_expansion_stays_held(self):
        self.assertFalse(self.comparison['approved_for_six'])
        self.assertIn('6종목 확대 판정 · 보류', self.markdown)
        self.assertNotIn('개선 확인', self.markdown)

    def test_unscored_review_cannot_assess_improvement(self):
        self.assertIsNone(self.comparison['review_scores'])
        self.assertIsNone(score_review(self.review))
        self.assertFalse(assesses_improvement(
            self.comparison['results'], self.review,
            self.comparison['signature']))
        # The paid path was not run; the table says so instead of
        # presenting invented usage or scores.
        self.assertEqual(self.comparison['status']['openai'], 'missing_api_key')
        self.assertIn('미평가', self.markdown)
        self.assertIn('미측정', self.markdown)
