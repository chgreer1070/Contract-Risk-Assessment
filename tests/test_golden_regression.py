"""
Answer-key (golden dataset) regression tests.

Each case in golden/cases/*.json pairs an input pipeline `state` with an
`expect` block. Running the case through generate_dashboard_html and comparing
the extracted data island against the answer key gives a deterministic
regression gate (no LLM), enforcing the "deterministic floors" from the design:
schema completeness, citation validity, and correct bands/scores/weighted index.
"""

import glob
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generate_dashboard import generate_dashboard_html  # noqa: E402

CASES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'golden', 'cases'
)
CASE_FILES = sorted(glob.glob(os.path.join(CASES_DIR, '*.json')))

REQUIRED_RISK_FIELDS = (
    'riskType', 'clauseReference', 'riskLevel', 'likelihood', 'score',
    'band', 'rationale', 'citations', 'playbookRef', 'mandatoryEscalation',
)


def _contract_data(html):
    m = re.search(
        r'<script type="application/json" id="contract-data">\n(.*?)\n</script>',
        html, re.DOTALL,
    )
    assert m, "contract-data island not found"
    return json.loads(m.group(1))


def _load(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def test_golden_cases_exist():
    assert CASE_FILES, "no golden cases found under golden/cases/"


@pytest.mark.parametrize('path', CASE_FILES, ids=[os.path.basename(p) for p in CASE_FILES])
def test_golden_case(path):
    case = _load(path)
    if 'id' in case:
        stem = os.path.splitext(os.path.basename(path))[0]
        assert case['id'] == stem, f"{path}: id {case['id']!r} does not match the filename"
    data = _contract_data(generate_dashboard_html(case['state']))
    exp = case['expect']

    # Deterministic floor 1: schema completeness on every risk.
    for r in data['riskAssessment']:
        for field in REQUIRED_RISK_FIELDS:
            assert field in r, f"{case['name']}: risk missing field '{field}'"

    # Deterministic floor 2: no unverified citation is ever shipped.
    for r in data['riskAssessment']:
        for c in r['citations']:
            assert c['verified'] is True, f"{case['name']}: shipped an unverified citation"

    if 'allCitationsVerified' in exp:
        all_verified = all(
            c['verified'] for r in data['riskAssessment'] for c in r['citations']
        )
        assert all_verified == exp['allCitationsVerified']

    if 'clauseCount' in exp:
        assert len(data['keyClauses']) == exp['clauseCount']

    if 'weightedRiskScore' in exp:
        assert data['weightedRiskScore'] == exp['weightedRiskScore']

    # Per-risk answer key, matched by clause reference.
    for er in exp.get('risks', []):
        matches = [r for r in data['riskAssessment'] if r['clauseReference'] == er['clauseReference']]
        assert matches, f"{case['name']}: expected risk '{er['clauseReference']}' not found"
        r = matches[0]
        for key in ('riskLevel', 'likelihood', 'score', 'band'):
            if key in er:
                assert r[key] == er[key], (
                    f"{case['name']} [{er['clauseReference']}] {key}: {r[key]} != {er[key]}"
                )

    # CRA-02 inventory-recovery screening (manufacturing fixtures only).
    if 'inventoryRecovery' in exp:
        got = data.get('inventoryRecovery')
        assert got is not None, f"{case['name']}: expected inventoryRecovery on data"
        want = exp['inventoryRecovery']
        assert got.get('unavailable') is want.get('unavailable')
        if want.get('unavailable'):
            assert got.get('message')
        else:
            assert len(got.get('topics') or []) == len(want.get('topics') or [])
            for actual, expected in zip(got['topics'], want['topics'], strict=True):
                assert actual['id'] == expected['id']
                assert actual['title'] == expected['title']
                assert actual['status'] == expected['status'], (
                    f"{case['name']} [{expected['id']}] status: "
                    f"{actual['status']!r} != {expected['status']!r}"
                )
                labels = [q['label'] for q in actual.get('quotes') or []]
                if 'quoteLabels' in expected:
                    assert sorted(labels) == sorted(expected['quoteLabels']), (
                        f"{case['name']} [{expected['id']}] labels: "
                        f"{labels!r} != {expected['quoteLabels']!r}"
                    )
                if 'hasProposedAsk' in expected:
                    has_ask = bool(actual.get('proposedAsk'))
                    assert has_ask is expected['hasProposedAsk'], (
                        f"{case['name']} [{expected['id']}] proposedAsk present="
                        f"{has_ask} expected {expected['hasProposedAsk']}"
                    )

    # CRA-03 demand-commitment screening (manufacturing fixtures only).
    if 'demandCommitments' in exp:
        got = data.get('demandCommitments')
        assert got is not None, f"{case['name']}: expected demandCommitments on data"
        want = exp['demandCommitments']
        assert got.get('unavailable') is want.get('unavailable')
        if want.get('unavailable'):
            assert got.get('message')
        else:
            assert len(got.get('topics') or []) == len(want.get('topics') or [])
            for actual, expected in zip(got['topics'], want['topics'], strict=True):
                assert actual['id'] == expected['id']
                assert actual['title'] == expected['title']
                assert actual['status'] == expected['status'], (
                    f"{case['name']} [{expected['id']}] status: "
                    f"{actual['status']!r} != {expected['status']!r}"
                )
                labels = [q['label'] for q in actual.get('quotes') or []]
                if 'quoteLabels' in expected:
                    assert sorted(labels) == sorted(expected['quoteLabels']), (
                        f"{case['name']} [{expected['id']}] labels: "
                        f"{labels!r} != {expected['quoteLabels']!r}"
                    )
                if 'hasProposedAsk' in expected:
                    has_ask = bool(actual.get('proposedAsk'))
                    assert has_ask is expected['hasProposedAsk'], (
                        f"{case['name']} [{expected['id']}] proposedAsk present="
                        f"{has_ask} expected {expected['hasProposedAsk']}"
                    )

    # CRA-04 pricing / tariff / payment screening (manufacturing fixtures only).
    if 'pricingPayment' in exp:
        got = data.get('pricingPayment')
        assert got is not None, f"{case['name']}: expected pricingPayment on data"
        want = exp['pricingPayment']
        assert got.get('unavailable') is want.get('unavailable')
        if want.get('unavailable'):
            assert got.get('message')
        else:
            assert len(got.get('topics') or []) == len(want.get('topics') or [])
            for actual, expected in zip(got['topics'], want['topics'], strict=True):
                assert actual['id'] == expected['id']
                assert actual['title'] == expected['title']
                assert actual['status'] == expected['status'], (
                    f"{case['name']} [{expected['id']}] status: "
                    f"{actual['status']!r} != {expected['status']!r}"
                )
                labels = [q['label'] for q in actual.get('quotes') or []]
                if 'quoteLabels' in expected:
                    assert sorted(labels) == sorted(expected['quoteLabels']), (
                        f"{case['name']} [{expected['id']}] labels: "
                        f"{labels!r} != {expected['quoteLabels']!r}"
                    )
                if 'hasProposedAsk' in expected:
                    has_ask = bool(actual.get('proposedAsk'))
                    assert has_ask is expected['hasProposedAsk'], (
                        f"{case['name']} [{expected['id']}] proposedAsk present="
                        f"{has_ask} expected {expected['hasProposedAsk']}"
                    )

    if case.get('comparePhraseRemoval'):
        risks = data['riskAssessment']
        assert len(risks) >= 2, f"{case['name']}: phrase-removal pair needs two risks"
        first = risks[0]
        for other in risks[1:]:
            for key in ('riskLevel', 'likelihood', 'score'):
                assert other[key] == first[key], (
                    f"{case['name']}: {key} changed when the negated phrase was removed "
                    f"({other[key]!r} != {first[key]!r})"
                )
