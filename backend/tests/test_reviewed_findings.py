"""The published issuer insight and synthesis context use the reviewed evidence."""
import json
import unittest
from unittest.mock import patch

from deep_research import ResearchDraft, review_draft, run_deep_research, synthesis_evidence
from tests.test_research import FixtureModel, bundles, insight


class ReviewedFindingTests(unittest.TestCase):
    def setUp(self):
        self.snapshot, self.portfolio, self.macro = bundles()
        self.source_id = self.portfolio['sources'][0]['id']
        self.payload = {'sources': self.portfolio['sources'], 'positions': self.snapshot['positions']}

    def test_rejected_duplicate_citation_cannot_return_in_report_or_api(self):
        source_id = self.source_id

        class DuplicateModel(FixtureModel):
            def research(self, payload):
                return ResearchDraft(insights=[
                    insight(source_id, evidence_ids=[source_id, 'Eunknown']),
                    insight(source_id, evidence_ids=[source_id, source_id], monitor='다음 분기의 현금 회수 확인'),
                ])

        result = run_deep_research(DuplicateModel(), self.snapshot, self.portfolio, self.macro)
        company = result['research_v2']['companies'][0]
        self.assertEqual([i['evidence_ids'] for i in company['insights']], [[source_id]])
        self.assertEqual(company['insights'][0]['monitor'], '다음 분기의 현금 회수 확인')
        self.assertEqual([entry['accepted'] for entry in company['quality_audit']], [False, True])
        from server import report
        self.assertEqual(report(result)['research_v2']['quality']['accepted_insights'], 1)

    def test_distinct_countercase_and_monitor_receive_separate_verdicts(self):
        draft = ResearchDraft(insights=[
            insight(self.source_id, countercase='현금 회수가 빠를 수 있습니다.', monitor='단기 매출 확인'),
            insight(self.source_id, countercase='현금 회수가 지연될 수 있습니다.', monitor='장기 현금 회수 확인'),
        ])
        self_check = self

        class SkepticalModel(FixtureModel):
            def review(self, role, payload):
                self_check.assertEqual(len(payload['items']), 2)
                result = super().review(role, payload)
                result.decisions[0].supported = False
                # The second item remains eligible regardless of the rejected duplicate.
                result.decisions[1].duplicate_of = result.decisions[0].item_id
                return result

        kept, audit, checked = review_draft(SkepticalModel(), draft, self.payload)
        self.assertEqual([entry['accepted'] for entry in audit], [False, True])
        self.assertEqual(kept, [draft.insights[1].model_dump()])
        self.assertEqual(checked.watchlist, [draft.insights[1].monitor])
        self.assertEqual(checked.findings[0].counterpoint, kept[0]['countercase'])

    def test_shared_body_published_once_after_both_variants_pass(self):
        first = insight(self.source_id)
        other = insight(self.source_id, kind='scenario', monitor='다음 수주 공시 확인')
        kept, audit, checked = review_draft(FixtureModel(), ResearchDraft(insights=[first, other]), self.payload)
        self.assertEqual(len(checked.findings), 1)
        self.assertEqual(kept, [first.model_dump()])
        self.assertEqual(checked.watchlist, [first.monitor])
        self.assertTrue(all(entry['accepted'] for entry in audit))


def finding(name, ids):
    return dict(subject=name, claim=name, kind='inference', evidence_ids=ids,
                counterpoint='alternative', revisit_when='next filing')


def source(eid, content='content', kind='financial'):
    return dict(id=eid, content=content, kind=kind)


class SynthesisContextTests(unittest.TestCase):
    def test_later_whole_claim_fits_after_larger_bundle_is_skipped(self):
        sources = [source('A'), source('B', 'x'*1000), source('M', kind='indicator')]
        payload = synthesis_evidence([finding('large', ['A','B']),finding('supported', ['A'])],
                                     [finding('macro',['M'])], sources,
                                     {'link_char_budget':300,'profile':'ollama'})
        self.assertEqual(payload['portfolio_agent']['findings'], [finding('supported',['A'])])
        self.assertEqual(payload['source_groups'], {'portfolio':['A'], 'macro':['M']})
        self.assertEqual([item['id'] for item in payload['sources']], ['A','M'])
        self.assertIn('기업 1/2개', payload['warnings'][0])

    def test_shared_sources_count_once_and_cannot_stand_in_for_both_sides(self):
        sources = [source('A'), source('M'), source('shared')]
        budget = sum(len(json.dumps(row, ensure_ascii=False)) for row in sources)
        payload = synthesis_evidence([finding('issuer',['A','shared'])], [finding('macro',['M','shared'])],
                                     sources, {'link_char_budget':budget,'profile':'openai'})
        self.assertEqual(payload['source_groups'], {'portfolio':['A'], 'macro':['M']})
        self.assertEqual(len(payload['sources']), 3)
        self.assertEqual(payload['macro_agent']['findings'][0]['evidence_ids'], ['M','shared'])
        payload = synthesis_evidence([finding('issuer',['shared'])], [finding('macro',['shared'])],
                                     sources, {'profile':'openai'})
        self.assertEqual(payload['sources'], [])
        self.assertFalse(payload['macro_agent']['findings'])

    def test_character_limit_does_not_override_utf8_limit(self):
        sources = [source('A','가'*1700), source('M'), source('C')]
        with patch.dict('os.environ', {'OLLAMA_NUM_CTX':'9000','OLLAMA_NUM_PREDICT':'4096'}):
            payload = synthesis_evidence([finding('too many bytes',['A']), finding('fit',['C'])],
                                         [finding('macro',['M'])], sources,
                                         {'profile':'ollama','link_char_budget':2000})
        self.assertEqual(payload['portfolio_agent']['findings'], [finding('fit',['C'])])

    def test_source_keeps_shared_status_if_one_claim_is_trimmed(self):
        sources = [source('S'), source('M'), source('B','x'*1000)]
        payload = synthesis_evidence([finding('issuer',['S'])],
                                     [finding('macro with shared citation',['S','M','B']), finding('macro only',['M'])],
                                     sources, {'link_char_budget':300,'profile':'ollama'})
        self.assertEqual(payload['source_groups'], {'portfolio': [], 'macro': []})

    def test_repeated_source_rows_do_not_expand_the_budgeted_payload(self):
        sources = [source('A'), source('M')]
        arguments = ([finding('issuer',['A'])], [finding('macro',['M'])])
        settings = {'link_char_budget':200,'profile':'ollama'}
        payload = synthesis_evidence(*arguments, sources * 32, settings)
        self.assertEqual(payload['sources'], sources)
        with self.assertRaisesRegex(ValueError, '다른 내용'):
            synthesis_evidence(*arguments, sources + [source('A', 'conflicting content')], settings)
