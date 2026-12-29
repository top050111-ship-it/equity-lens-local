# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic offline bundles and a fixed-decision model for gate tests.

Nothing here calls a real model or network: the model returns canned
compact decisions so the real observation-restoration, evidence-review
and cross-review gates run deterministically.  Every source is labelled
합성 fixture and uses invented symbols/values; these bundles must never
be presented as real filings, fund documents, or model-quality evidence.
"""
import json

from agents import Model
from tests.test_research import FixtureModel


class FixedDecisionModel(Model):
    """Canned compact decisions; review verdicts come from FixtureModel."""

    def __init__(self, topic, interpretation, mechanism, countercase,
                 *, reject=False, bad_quote=False):
        self.backend = 'ollama'
        self.telemetry = []
        self.calls = []
        self.topic = topic
        self.interpretation = interpretation
        self.mechanism = mechanism
        self.countercase = countercase
        self.reject = reject
        self.bad_quote = bad_quote

    def _generate_compact(self, system, payload, output_type, role, schema):
        self.calls.append(role)
        if role == 'macro':
            return output_type(findings=[dict(
                observation_id='O0',
                interpretation='금리가 높게 유지되면 미래 현금흐름의 할인 부담이 커질 수 있다.',
                counterpoint='성장 기대가 개선되면 영향을 줄일 수 있다.')])
        if role == 'issuer_research':
            choice = payload['observation_choices'][0]
            return output_type(insights=[dict(
                topic=self.topic, observation_ids=[choice['observation_id']],
                interpretation=self.interpretation, mechanism=self.mechanism,
                countercase=self.countercase, impact='uncertain')])
        if role == 'synthesis':
            groups = payload['source_groups']
            return output_type(findings=[dict(
                company_evidence_id=groups['portfolio'][0],
                macro_evidence_id=groups['macro'][0], horizon='medium',
                mechanism='금리가 높게 유지되면 관측이 이어져도 미래 현금흐름의 할인 부담이 커질 수 있다.',
                counterpoint='이익 개선이 할인 부담을 상쇄할 수 있다.')])
        raise AssertionError(role)

    def review(self, role, payload):
        self.calls.append(role + '_review')
        return FixtureModel(reject=self.reject,
                            bad_quote=self.bad_quote).review(role, payload)


def dart_model(**kwargs):
    return FixedDecisionModel(
        'growth',
        '매출이 유지된다면 현금 회수 여부를 함께 살펴야 한다.',
        '매출채권 회수에 따라 현금 유입이 달라질 수 있다.',
        '회수가 지연되면 현금 유입도 늦어질 수 있다.', **kwargs)


def etf_model(**kwargs):
    return FixedDecisionModel(
        'fund_structure',
        '추종 목표가 유지된다면 비용과 추종 오차를 함께 살펴야 한다.',
        '운용 비용이 누적되면 지수와의 차이가 커질 수 있다.',
        '비용이 낮아지면 차이가 줄어들 수 있다.', **kwargs)


def macro_bundle():
    source = {
        'id': 'Emacrofixture1', 'provider': 'FRED',
        'title': '미국 10년물 국채금리',
        'url': 'https://fred.stlouisfed.org/series/DGS10',
        'content': json.dumps({
            'series_id': 'DGS10', 'units': 'Percent', 'frequency': 'Daily',
            'observations': [{'date': '2025-11-10', 'value': '4.13'},
                             {'date': '2025-11-07', 'value': '4.11'}]}),
        'observed_at': None, 'retrieved_at': '2025-11-10T00:00:00+00:00',
        'kind': 'indicator', 'content_scope': '합성 fixture; 실제 관측 아님',
    }
    return {'sources': [source], 'warnings': [], 'coverage': '합성 fixture'}


def dart_bundle():
    """A Korean DART-shaped financial source with invented values.

    The symbol is a fictional six-digit code and the amount is a round
    synthetic number, so no real company's filing is impersonated.
    """
    content = json.dumps({
        'symbol': '900001', 'period_start': '2025-07-01',
        'period_end': '2025-09-30', 'basis': 'quarter', 'scope': 'CFS',
        'unit': 'KRW', 'filed': '2025-10-31',
        'period_label': '3개월 단일분기',
        'facts': [{'metric': 'revenue', 'value': '1000000',
                   'tag': 'dart:revenue', 'display': '1000000 KRW'}]},
        ensure_ascii=False)
    source = {
        'id': 'Edartfixture01', 'provider': 'OpenDART',
        'title': '합성 DART 재무수치 2025-09-30 quarter',
        'url': 'https://dart.fss.or.kr', 'content': content,
        'observed_at': '2025-09-30T00:00:00+00:00',
        'retrieved_at': '2025-11-10T00:00:00+00:00', 'kind': 'financial',
        'symbols': ['900001'], 'primary': True,
        'content_scope': '합성 fixture; 실제 공시 아님',
        'period_end': '2025-09-30', 'period_start': '2025-07-01',
        'basis': 'quarter',
    }
    snapshot = {
        'as_of': '2025-11-10T22:00:00+00:00',
        'positions': [{'symbol': '900001', 'name': '합성 한국 기업',
                       'market': 'KOSPI', 'currency': 'KRW',
                       'weight_pct': 100, 'price_quality': '합성 fixture'}],
        'warnings': []}
    dossier = {'symbol': '900001', 'asset_type': 'company',
               'sector': 'general', 'records': [], 'metrics': [],
               'warnings': [], 'source_ids': [source['id']]}
    portfolio = {'sources': [source], 'warnings': [],
                 'dossiers': {'900001': dossier}}
    return snapshot, portfolio, macro_bundle()


def etf_bundle():
    """An ETF fund-document source; the fund has no company financials."""
    source = {
        'id': 'Eetffixture001', 'provider': '합성 운용사',
        'title': '합성 ETF 상품설명서', 'url': 'https://example.com/etf',
        'content': ('합성 상품설명서: 이 상품은 합성 지수의 수익률을 추종하는 것을 '
                    '목표로 하며 운용 비용과 추종 오차가 발생할 수 있다. '
                    '실제 상품 문서가 아니다.'),
        'observed_at': '2025-11-01T00:00:00+00:00',
        'retrieved_at': '2025-11-10T00:00:00+00:00',
        'kind': 'fund_document', 'symbols': ['SYNETF'], 'primary': True,
        'content_scope': '합성 fixture; 실제 상품 문서 아님',
        'document_date': '2025-11-01',
    }
    snapshot = {
        'as_of': '2025-11-10T22:00:00+00:00',
        'positions': [{'symbol': 'SYNETF', 'name': '합성 ETF',
                       'market': 'NASDAQ', 'currency': 'USD',
                       'weight_pct': 100, 'price_quality': '합성 fixture'}],
        'warnings': []}
    dossier = {'symbol': 'SYNETF', 'asset_type': 'fund', 'sector': 'fund',
               'records': [], 'metrics': [], 'warnings': [],
               'source_ids': [source['id']]}
    portfolio = {'sources': [source], 'warnings': [],
                 'dossiers': {'SYNETF': dossier}}
    return snapshot, portfolio, macro_bundle()
