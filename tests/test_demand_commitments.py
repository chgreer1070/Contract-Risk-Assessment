"""CRA-03 manufacturer demand-commitment screening tests (AC1–AC8)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import generate_dashboard as gd  # noqa: E402
from generate_dashboard import (  # noqa: E402
    _DC_EXPOSURE_PHRASES,
    _DC_FORECAST_BINDING_PHRASES,
    _DC_RESCHEDULE_ACTION_PHRASES,
    _DC_RESCHEDULE_QUALIFIER_PHRASES,
    _dc_has_commitment,
    _dc_has_exposure,
    _label_demand_sentence,
    build_contract_data,
    build_demand_commitments,
    format_demand_commitments_panel,
    generate_dashboard_html,
    inject_demand_commitments_panel,
    load_playbook,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = os.path.join(ROOT, 'golden', 'cases')
HTML_PATH = os.path.join(ROOT, 'contract_visualization.html')
MFG_PLAYBOOK = os.path.join(ROOT, 'playbooks', 'manufacturing.json')

_CSP_META_SHA256 = 'aea39af076c69d2494a6e9eecc51aae0f0c84be19108e1f6e631b102c2d69a90'
_INLINE_SCRIPT_SHA256 = '1b5d706099331a329e82b9bdae08ab02e88a2701e3ec825523e3c2971b524a58'

_EXISTING_GOLDEN_STEMS = [
    'cra02_inventory_exposure',
    'cra02_inventory_missing',
    'cra02_inventory_mixed',
    'cra02_inventory_protected',
    'manufacturing_msa',
    'markdown_low',
    'negation-less',
    'negation-never',
    'negation-no',
    'negation-no-material-risk',
    'negation-non',
    'negation-not',
    'negation-not-a',
    'negation-not-a-material-risk',
    'negation-without',
    'no_source_clause',
    'positive-unnegated-phrase',
    'structured_basic',
    'unlikely-sentence',
]


def _load_case(stem):
    with open(os.path.join(CASES, f'{stem}.json'), encoding='utf-8') as handle:
        return json.load(handle)


def _contract_data(html):
    match = re.search(
        r'<script type="application/json" id="contract-data">\n(.*?)\n</script>',
        html,
        re.DOTALL,
    )
    assert match, 'contract-data island not found'
    return json.loads(match.group(1))


def _csp_meta(html):
    match = re.search(r'<meta http-equiv="Content-Security-Policy"[^>]*>', html)
    assert match
    return match.group(0)


def _inline_script(html):
    open_tag = '<script>'
    index = html.find(open_tag)
    assert index != -1
    start = index + len(open_tag)
    end = html.find('</script>', start)
    assert end != -1
    return html[start:end]


def _empty_mfg_state(**overrides):
    state = {
        'contract_type': 'manufacturing',
        'key_clauses_data': [],
        'risk_assessment_data': [],
        'recommended_actions': '',
    }
    state.update(overrides)
    return state


# --- CRA-03-AC1: playbook demandCommitments rules ---------------------------

def test_ac1_manufacturing_playbook_demand_commitment_rules():
    with open(MFG_PLAYBOOK, encoding='utf-8') as handle:
        on_disk = json.load(handle)
    pb = load_playbook('manufacturing')
    assert pb['version'] == on_disk['version'] == '2026-12-28-cra04'
    assert pb['version'] != '2026-12-28'
    assert len(pb['entries']) == 15
    assert [e['id'] for e in pb['entries']] == [e['id'] for e in on_disk['entries']]
    for live, saved in zip(pb['entries'], on_disk['entries'], strict=True):
        assert live == saved
    assert pb['inventoryRecovery'] == on_disk['inventoryRecovery']
    # 15 scored entries + 3 inventory topics + 3 demand topics = 21 rules
    # (pricingPayment is separate; CRA-03 topics stay intact)
    assert (
        len(pb['entries'])
        + len(pb['inventoryRecovery']['topics'])
        + len(pb['demandCommitments']['topics'])
    ) == 21
    assert 'pricingPayment' in pb
    assert len(pb['pricingPayment']['topics']) == 3

    topics = pb['demandCommitments']['topics']
    assert [t['title'] for t in topics] == [
        'Forecast commitments',
        'Long-lead components',
        'Rescheduling and order cancellation',
    ]
    assert topics[0]['id'] == 'forecast_commitment'
    assert topics[0]['match'] == [
        'forecast', 'forecasts', 'forecasted', 'forecasting',
    ]
    assert topics[0]['proposedAsk'] == (
        "Customer makes the portion of each forecast covering Manufacturer's "
        "procurement lead time binding, or authorizes Manufacturer to purchase "
        "components against that forecast at Customer's cost."
    )
    assert topics[1]['id'] == 'long_lead_components'
    assert topics[1]['match'] == [
        'long-lead', 'long lead', 'lead time', 'lead times',
        'lead-time', 'lead-times',
    ]
    assert topics[1]['proposedAsk'] == (
        'Customer authorizes long-lead component purchases against its '
        'forecasts and pays for those authorized purchases if Customer '
        'reduces or cancels demand.'
    )
    assert topics[2]['id'] == 'reschedule_cancellation'
    assert topics[2]['match'] == [
        'reschedule', 'reschedules', 'rescheduled', 'rescheduling',
        'defer delivery', 'defer deliveries', 'postpone delivery',
        'postpone deliveries', 'defer firm order', 'defer firm orders',
        'defer order', 'defer orders', 'postpone firm order',
        'postpone firm orders', 'postpone order', 'postpone orders',
        'cancel any order', 'cancel orders',
        'cancel an order', 'cancel any purchase order', 'cancel purchase orders',
        'cancel a purchase order', 'cancel firm orders',
        'cancellation of orders', 'cancellation of purchase orders',
        'order cancellation', 'order cancellations',
    ]
    assert topics[2]['proposedAsk'] == (
        'Customer may reschedule or cancel firm orders only within agreed '
        'time limits and reimburses Manufacturer for resulting supplier '
        'cancellation, storage and production costs.'
    )


# --- CRA-03-AC2 / AC3 / AC4: classification via golden cases ----------------

@pytest.mark.parametrize('stem', [
    'cra03_demand_exposure',
    'cra03_demand_protected',
    'cra03_demand_missing',
    'cra03_demand_mixed',
])
def test_ac2_to_ac4_golden_demand_cases(stem):
    case = _load_case(stem)
    data = build_contract_data(case['state'])
    want = case['expect']['demandCommitments']
    got = data['demandCommitments']
    assert got['unavailable'] is False
    assert [t['status'] for t in got['topics']] == [
        t['status'] for t in want['topics']
    ]
    for actual, expected in zip(got['topics'], want['topics'], strict=True):
        labels = [q['label'] for q in actual['quotes']]
        assert sorted(labels) == sorted(expected['quoteLabels'])
        assert bool(actual.get('proposedAsk')) is expected['hasProposedAsk']


@pytest.mark.parametrize('phrase', list(_DC_EXPOSURE_PHRASES['forecast_commitment']))
def test_ac2_every_forecast_exposure_phrase(phrase):
    sentence = f'The forecast clause states that {phrase} under this agreement.'
    assert _dc_has_exposure(sentence, 'forecast_commitment')
    assert _label_demand_sentence(sentence, 'forecast_commitment') == (
        'Manufacturer exposure'
    )


@pytest.mark.parametrize('phrase', list(_DC_EXPOSURE_PHRASES['long_lead_components']))
def test_ac2_every_long_lead_exposure_phrase(phrase):
    sentence = f'Regarding long-lead parts, {phrase} for those components.'
    assert _dc_has_exposure(sentence, 'long_lead_components')
    assert _label_demand_sentence(sentence, 'long_lead_components') == (
        'Manufacturer exposure'
    )


@pytest.mark.parametrize('action', list(_DC_RESCHEDULE_ACTION_PHRASES))
@pytest.mark.parametrize('qualifier', list(_DC_RESCHEDULE_QUALIFIER_PHRASES))
def test_ac2_every_reschedule_exposure_pair(action, qualifier):
    sentence = f'{action} firm orders {qualifier}.'
    assert _dc_has_exposure(sentence, 'reschedule_cancellation')
    assert _label_demand_sentence(sentence, 'reschedule_cancellation') == (
        'Manufacturer exposure'
    )


def test_ac2_reschedule_manufacturer_shall_bear_alone():
    sentence = 'Manufacturer shall bear all order cancellation costs.'
    assert _dc_has_exposure(sentence, 'reschedule_cancellation')


@pytest.mark.parametrize('phrase', list(_DC_FORECAST_BINDING_PHRASES))
def test_ac3_every_forecast_binding_phrase(phrase):
    sentence = f'{phrase} for the stated horizon.'
    assert _dc_has_commitment(sentence, 'forecast_commitment')
    assert _label_demand_sentence(sentence, 'forecast_commitment') == (
        'Customer commitment'
    )


@pytest.mark.parametrize('verb', ['shall', 'will', 'must'])
@pytest.mark.parametrize('action', ['purchase', 'pay', 'reimburse'])
@pytest.mark.parametrize('topic_id', [
    'forecast_commitment', 'long_lead_components', 'reschedule_cancellation',
])
def test_ac3_every_customer_shall_pay_variant(verb, action, topic_id):
    term = {
        'forecast_commitment': 'forecast',
        'long_lead_components': 'long-lead',
        'reschedule_cancellation': 'order cancellation',
    }[topic_id]
    sentence = f'Customer {verb} {action} Manufacturer for the {term} exposure.'
    assert _dc_has_commitment(sentence, topic_id)
    assert _label_demand_sentence(sentence, topic_id) == 'Customer commitment'


def test_ac3_curly_apostrophe_matches_but_display_keeps_original():
    # Curly apostrophe in Manufacturer's (U+2019)
    sentence = (
        "Long-lead components are procured at Manufacturer\u2019s own risk."
    )
    state = _empty_mfg_state(contract_text=sentence)
    topic = build_contract_data(state)['demandCommitments']['topics'][1]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['text'] == sentence
    assert '\u2019' in topic['quotes'][0]['text']


def test_both_exposure_and_commitment_is_needs_review_label():
    sentence = (
        'Customer shall purchase against the forecast and Customer has no '
        'obligation for overages.'
    )
    assert _label_demand_sentence(sentence, 'forecast_commitment') == 'Needs review'


def test_commitment_with_exclusion_word_is_needs_review():
    state = _empty_mfg_state(
        contract_text=(
            'Customer shall purchase forecast materials unless Manufacturer '
            'agrees otherwise.'
        ),
    )
    topic = build_contract_data(state)['demandCommitments']['topics'][0]
    assert topic['status'] == 'Needs review'
    assert topic['quotes'][0]['label'] == 'Needs review'


@pytest.mark.parametrize('party', [
    'Manufacturer', 'Supplier', 'Seller', 'Contractor',
])
def test_manufacturer_only_binding_is_not_customer_commitment(party):
    sentence = f'The forecast is binding on {party} only.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['demandCommitments']['topics'][0]
    assert topic['status'] != 'Customer commitment stated'
    assert topic['status'] in (
        'Exposure — negotiate before signing',
        'Needs review',
    )
    assert topic['quotes'][0]['text'] == sentence
    assert topic['quotes'][0]['label'] != 'Customer commitment'
    assert topic.get('proposedAsk')


@pytest.mark.parametrize('sentence', [
    'The forecast is binding for the procurement window.',
    'Forecasts are binding on Customer for authorized buys.',
    'The forecast is binding on Buyer only.',
    'Forecasts are binding on the Customer.',
])
def test_customer_or_neutral_binding_stays_customer_commitment(sentence):
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['demandCommitments']['topics'][0]
    assert topic['status'] == 'Customer commitment stated'
    assert topic['quotes'][0]['label'] == 'Customer commitment'
    assert 'proposedAsk' not in topic


@pytest.mark.parametrize('sentence', [
    'The forecast is binding on Manufacturer and Customer.',
    'The forecast is binding on Customer and Manufacturer.',
    'The forecast is binding on both Manufacturer and Customer.',
    'The forecast is binding on Supplier and Buyer.',
])
def test_joint_binding_party_list_is_customer_commitment(sentence):
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['demandCommitments']['topics'][0]
    assert topic['status'] == 'Customer commitment stated'
    assert topic['quotes'][0]['text'] == sentence
    assert topic['quotes'][0]['label'] == 'Customer commitment'
    assert 'proposedAsk' not in topic


def test_pure_manufacturer_binding_control_keeps_proposed_ask():
    sentence = 'The forecast is binding on Manufacturer.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['demandCommitments']['topics'][0]
    assert topic['status'] != 'Customer commitment stated'
    assert topic['status'] in (
        'Exposure — negotiate before signing',
        'Needs review',
    )
    assert topic['quotes'][0]['text'] == sentence
    assert topic['quotes'][0]['label'] != 'Customer commitment'
    assert topic.get('proposedAsk')


def test_protected_golden_still_customer_commitment_after_party_check():
    data = build_contract_data(_load_case('cra03_demand_protected')['state'])
    topics = data['demandCommitments']['topics']
    assert all(t['status'] == 'Customer commitment stated' for t in topics)


@pytest.mark.parametrize('sentence', [
    'Customer may defer firm orders at any time.',
    'Customer may postpone firm orders without penalty.',
])
def test_defer_or_postpone_firm_orders_selected_as_exposure(sentence):
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = next(
        t for t in data['demandCommitments']['topics']
        if t['id'] == 'reschedule_cancellation'
    )
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert [q['text'] for q in topic['quotes']] == [sentence]
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


# --- CRA-03-AC5: non-manufacturing / fallback / independence (5 cases) ------

def test_ac5_1_default_contract_type_has_no_demand_panel():
    html = generate_dashboard_html({
        'contract_type': 'default',
        'key_clauses': '', 'risk_assessment_report': '', 'recommended_actions': '',
    })
    assert 'demandCommitmentsPanel' not in html
    assert 'demandCommitments' not in _contract_data(html)


def test_ac5_2_missing_contract_type_has_no_demand_panel():
    html = generate_dashboard_html({
        'key_clauses_data': [], 'risk_assessment_data': [], 'recommended_actions': '',
    })
    assert 'demandCommitmentsPanel' not in html
    assert 'demandCommitments' not in _contract_data(html)


def test_ac5_3_unavailable_when_playbook_lacks_demand_commitments(monkeypatch):
    monkeypatch.setattr(gd, 'load_playbook', lambda contract_type='default': {
        'version': 'test',
        'entries': [],
        'inventoryRecovery': {
            'topics': [{
                'id': 'excess_obsolete',
                'title': 'Excess and obsolete inventory',
                'match': ['excess inventory'],
                'proposedAsk': 'Ask',
            }],
        },
    })
    html = generate_dashboard_html(_empty_mfg_state(
        contract_text='Customer has no obligation to purchase excess inventory.',
    ))
    assert 'Forecast and order commitment check unavailable.' in html
    data = _contract_data(html)
    assert data['demandCommitments']['unavailable'] is True
    assert data['inventoryRecovery']['unavailable'] is False
    assert data['inventoryRecovery']['topics'][0]['status'] == (
        'Exposure — negotiate before signing'
    )


def test_ac5_4_inventory_unavailable_leaves_demand_independent(monkeypatch):
    monkeypatch.setattr(gd, 'load_playbook', lambda contract_type='default': {
        'version': 'test',
        'entries': [],
        'demandCommitments': {
            'topics': [{
                'id': 'forecast_commitment',
                'title': 'Forecast commitments',
                'match': ['forecast', 'forecasts'],
                'proposedAsk': 'Ask',
            }],
        },
    })
    html = generate_dashboard_html(_empty_mfg_state(
        contract_text='All forecasts are non-binding.',
    ))
    assert 'Inventory recovery check unavailable.' in html
    data = _contract_data(html)
    assert data['inventoryRecovery']['unavailable'] is True
    assert data['demandCommitments']['unavailable'] is False
    assert data['demandCommitments']['topics'][0]['status'] == (
        'Exposure — negotiate before signing'
    )


def test_ac5_5_extracted_clauses_fallback_with_section():
    state = _empty_mfg_state(
        key_clauses_data=[{
            'clauseType': 'Forecast',
            'section': 'Section 8.2',
            'extractedClause': 'All forecasts are non-binding.',
            'summary': 'Non-binding forecasts.',
        }],
    )
    data = build_contract_data(state)
    dc = data['demandCommitments']
    assert dc['sourceLabel'] == 'Based on extracted clauses only.'
    topic = dc['topics'][0]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['section'] == 'Section 8.2'


# --- CRA-03-AC6: regression on existing goldens + manufacturing_msa ---------

@pytest.mark.parametrize('stem', _EXISTING_GOLDEN_STEMS)
def test_ac6_existing_golden_expect_fields_still_pass(stem):
    case = _load_case(stem)
    data = build_contract_data(case['state'])
    exp = case['expect']
    if 'clauseCount' in exp:
        assert len(data['keyClauses']) == exp['clauseCount']
    if 'weightedRiskScore' in exp:
        assert data['weightedRiskScore'] == exp['weightedRiskScore']
    for er in exp.get('risks', []):
        matches = [
            r for r in data['riskAssessment']
            if r['clauseReference'] == er['clauseReference']
        ]
        assert matches
        risk = matches[0]
        for key in ('riskLevel', 'likelihood', 'score', 'band'):
            if key in er:
                assert risk[key] == er[key]
    if 'inventoryRecovery' in exp:
        got = data['inventoryRecovery']
        want = exp['inventoryRecovery']
        assert got['unavailable'] is want['unavailable']
        if not want['unavailable']:
            for actual, expected in zip(got['topics'], want['topics'], strict=True):
                assert actual['status'] == expected['status']


def test_ac6_manufacturing_msa_scores_bands_and_audit_count(tmp_path):
    case = _load_case('manufacturing_msa')
    state = case['state']
    data = build_contract_data(state)
    assert data['weightedRiskScore'] == 8.0
    assert [r['score'] for r in data['riskAssessment']] == [9, 9, 5]
    assert [r['band'] for r in data['riskAssessment']] == ['Walk', 'Walk', 'Negotiate']
    assert 'demandCommitments' in data
    assert 'inventoryRecovery' in data

    contract = tmp_path / 'mfg.txt'
    contract.write_text('synthetic manufacturing contract\n', encoding='utf-8')
    audit_path = tmp_path / 'mfg.score-audit.jsonl'
    generate_dashboard_html(
        state,
        input_path=str(contract),
        audit_path=str(audit_path),
        timestamp='2026-12-28T00:00:00Z',
    )
    lines = audit_path.read_text(encoding='utf-8').strip().splitlines()
    assert len(lines) == 3  # one per scored risk; panel adds none


# --- CRA-03-AC7: panel, CSP, XSS, truncation, non-embedding -----------------

def test_ac7_panel_position_after_inventory_above_stats():
    html = generate_dashboard_html(_load_case('cra03_demand_exposure')['state'])
    assert 'Forecast and order commitments — manufacturer view' in html
    assert 'id="demandCommitmentsPanel"' in html
    assert 'id="inventoryRecoveryPanel"' in html
    inv = html.find('id="inventoryRecoveryPanel"')
    dem = html.find('id="demandCommitmentsPanel"')
    stats = html.find('id="statsBar"')
    assert inv < dem < stats
    assert 'Screening only; not a legal approval.' in html
    assert 'Proposed ask — not from the contract' in html


def test_ac7_protected_hides_proposed_ask():
    html = generate_dashboard_html(_load_case('cra03_demand_protected')['state'])
    start = html.find('id="demandCommitmentsPanel"')
    assert start != -1
    # Bound the panel by its opening section tag through its closing tag.
    section_start = html.rfind('<section', 0, start)
    section_end = html.find('</section>', start) + len('</section>')
    panel = html[section_start:section_end]
    assert 'Customer commitment stated' in panel
    assert 'Proposed ask — not from the contract' not in panel


def test_ac7_xss_escaped_in_panel_and_data_island():
    payload = '<script>alert(1)</script>'
    state = _empty_mfg_state(
        contract_text=(
            f'All forecasts are non-binding {payload}.'
        ),
    )
    html = generate_dashboard_html(state)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
    island = _contract_data(html)
    quote = island['demandCommitments']['topics'][0]['quotes'][0]['text']
    assert payload in quote


def test_ac7_csp_and_inline_script_sha256_match_baseline():
    with open(HTML_PATH, encoding='utf-8') as handle:
        template = handle.read()
    html = generate_dashboard_html(_load_case('cra03_demand_exposure')['state'])
    assert _csp_meta(html) == _csp_meta(template)
    assert _inline_script(html) == _inline_script(template)
    assert hashlib.sha256(_csp_meta(template).encode()).hexdigest() == _CSP_META_SHA256
    assert hashlib.sha256(_inline_script(template).encode()).hexdigest() == (
        _INLINE_SCRIPT_SHA256
    )
    assert hashlib.sha256(_csp_meta(html).encode()).hexdigest() == _CSP_META_SHA256
    assert hashlib.sha256(_inline_script(html).encode()).hexdigest() == (
        _INLINE_SCRIPT_SHA256
    )


def test_ac7_truncated_warning_only_when_true():
    base = _load_case('cra03_demand_missing')['state']
    with_flag = dict(base, local_llm={'truncated': True})
    without_flag = dict(base, local_llm={'truncated': False})
    truncated = (
        'Contract text was truncated; forecast, lead-time and rescheduling '
        'terms may be in the unread portion.'
    )
    assert truncated in generate_dashboard_html(with_flag)
    assert truncated not in generate_dashboard_html(without_flag)
    assert truncated not in generate_dashboard_html(base)


def test_ac7_panel_does_not_embed_full_contract_text():
    long_text = (
        'Preamble that must not appear in the dashboard body. '
        'All forecasts are non-binding. '
        'Trailing confidential appendix that must not appear either.'
    )
    html = generate_dashboard_html(_empty_mfg_state(contract_text=long_text))
    assert 'Preamble that must not appear' not in html
    assert 'Trailing confidential appendix' not in html
    assert 'All forecasts are non-binding.' in html


def test_ac7_generate_dashboard_stays_standalone():
    source = open(os.path.join(ROOT, 'generate_dashboard.py'), encoding='utf-8').read()
    assert 'import calibration' not in source
    assert 'from calibration' not in source
    assert 'import local_llm' not in source
    assert 'from local_llm' not in source
    assert 'import tests' not in source
    assert 'from tests' not in source


def test_inject_requires_stats_bar():
    with pytest.raises(ValueError, match='stats bar'):
        inject_demand_commitments_panel(
            '<html><main class="dashboard"></main></html>',
            {'demandCommitments': {'unavailable': True, 'message': 'x'}},
        )


def test_format_panel_escapes_angle_brackets():
    panel = format_demand_commitments_panel({
        'unavailable': False,
        'truncatedWarning': False,
        'topics': [{
            'id': 'forecast_commitment',
            'title': 'Forecast commitments',
            'status': 'Needs review',
            'quotes': [{'text': 'See <b>forecast</b> here.', 'label': 'Needs review'}],
            'proposedAsk': 'Ask <script>',
        }],
    })
    assert '<b>forecast</b>' not in panel
    assert '&lt;b&gt;forecast&lt;/b&gt;' in panel
    assert '&lt;script&gt;' in panel


def test_build_demand_commitments_none_for_non_manufacturing():
    assert build_demand_commitments(
        {'contract_type': 'default'}, load_playbook('default'), [],
    ) is None
    assert build_demand_commitments({}, load_playbook('default'), []) is None


def test_classification_note_when_no_text_at_all():
    data = build_contract_data(_empty_mfg_state())
    assert data['demandCommitments']['note'] == 'No contract text available.'
    assert all(
        t['status'] == 'Not found — check before signing'
        for t in data['demandCommitments']['topics']
    )
