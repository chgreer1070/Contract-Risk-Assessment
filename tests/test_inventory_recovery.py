"""CRA-02 manufacturer inventory-recovery screening tests (AC1–AC8)."""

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
    build_contract_data,
    build_inventory_recovery,
    format_inventory_recovery_panel,
    generate_dashboard_html,
    inject_inventory_recovery_panel,
    load_playbook,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = os.path.join(ROOT, 'golden', 'cases')
HTML_PATH = os.path.join(ROOT, 'contract_visualization.html')
MFG_PLAYBOOK = os.path.join(ROOT, 'playbooks', 'manufacturing.json')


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


# --- CRA-02-AC1: playbook inventoryRecovery rules ---------------------------

def test_ac1_manufacturing_playbook_inventory_recovery_rules():
    with open(MFG_PLAYBOOK, encoding='utf-8') as handle:
        on_disk = json.load(handle)
    pb = load_playbook('manufacturing')
    assert pb['version'] == on_disk['version'] == '2026-12-28-cra03'
    assert pb['version'] != '2026-12-28'
    assert pb['version'] != '2026-12-24'
    assert len(pb['entries']) == 15
    assert [e['id'] for e in pb['entries']] == [e['id'] for e in on_disk['entries']]
    for live, saved in zip(pb['entries'], on_disk['entries'], strict=True):
        assert live == saved

    topics = pb['inventoryRecovery']['topics']
    assert [t['title'] for t in topics] == [
        'Excess and obsolete inventory',
        'NCNR components',
        'Inventory at exit',
    ]
    assert topics[0]['match'] == [
        'excess and obsolete', 'excess or obsolete', 'excess inventory',
        'obsolete inventory', 'excess materials', 'obsolete materials', 'E&O',
    ]
    assert topics[0]['proposedAsk'] == (
        "Customer purchases excess and obsolete inventory bought for its "
        "forecasts and orders at Manufacturer's cost."
    )
    assert topics[1]['match'] == [
        'NCNR', 'non-cancellable', 'noncancellable', 'non-cancelable',
        'noncancelable', 'non-returnable', 'nonreturnable',
    ]
    assert topics[1]['proposedAsk'] == (
        'Customer reimburses authorized NCNR component commitments and '
        'supplier cancellation charges.'
    )
    assert topics[2]['matchAllGroups'][0] == [
        'termination', 'terminate', 'terminated', 'cancellation',
        'cancelled', 'canceled', 'expiration',
    ]
    assert topics[2]['matchAllGroups'][1] == [
        'inventory', 'work in process', 'work-in-process', 'WIP',
        'raw materials', 'finished goods',
    ]
    assert topics[2]['proposedAsk'] == (
        'On termination or cancellation, Customer purchases finished goods, '
        'work in process and raw materials held for it.'
    )


# --- CRA-02-AC2 / AC3 / AC4 / AC5: classification via golden cases ----------

@pytest.mark.parametrize('stem', [
    'cra02_inventory_exposure',
    'cra02_inventory_protected',
    'cra02_inventory_missing',
    'cra02_inventory_mixed',
])
def test_ac2_to_ac5_golden_inventory_cases(stem):
    case = _load_case(stem)
    data = build_contract_data(case['state'])
    want = case['expect']['inventoryRecovery']
    got = data['inventoryRecovery']
    assert got['unavailable'] is False
    assert [t['status'] for t in got['topics']] == [
        t['status'] for t in want['topics']
    ]
    for actual, expected in zip(got['topics'], want['topics'], strict=True):
        labels = [q['label'] for q in actual['quotes']]
        assert sorted(labels) == sorted(expected['quoteLabels'])
        assert bool(actual.get('proposedAsk')) is expected['hasProposedAsk']


def test_classification_uses_extracted_clauses_when_no_contract_text():
    state = _empty_mfg_state(
        key_clauses_data=[{
            'clauseType': 'Inventory',
            'section': 'Section 12.1',
            'extractedClause': (
                'Customer has no obligation to purchase excess and obsolete '
                'inventory.'
            ),
            'summary': 'E&O exposure.',
        }],
    )
    data = build_contract_data(state)
    ir = data['inventoryRecovery']
    assert ir['sourceLabel'] == 'Based on extracted clauses only.'
    topic = ir['topics'][0]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['section'] == 'Section 12.1'


def test_classification_note_when_no_text_at_all():
    data = build_contract_data(_empty_mfg_state())
    assert data['inventoryRecovery']['note'] == 'No contract text available.'
    assert all(
        t['status'] == 'Not found — check before signing'
        for t in data['inventoryRecovery']['topics']
    )


def test_sentence_may_appear_under_more_than_one_topic():
    state = _empty_mfg_state(
        contract_text=(
            'On termination Customer has no obligation to purchase NCNR '
            'inventory held as finished goods.'
        ),
    )
    topics = {
        t['id']: t for t in build_contract_data(state)['inventoryRecovery']['topics']
    }
    assert topics['ncnr']['quotes']
    assert topics['inventory_at_exit']['quotes']
    assert topics['ncnr']['quotes'][0]['text'] == topics['inventory_at_exit']['quotes'][0]['text']


def test_commitment_with_unless_is_needs_review():
    state = _empty_mfg_state(
        contract_text=(
            'Customer shall purchase excess and obsolete inventory unless '
            'Manufacturer agrees otherwise.'
        ),
    )
    topic = build_contract_data(state)['inventoryRecovery']['topics'][0]
    assert topic['status'] == 'Needs review'
    assert topic['quotes'][0]['label'] == 'Needs review'


# --- CRA-02-AC6: panel, CSP, XSS, truncation, unavailable, non-mfg ----------

def test_ac6_panel_on_manufacturing_dashboard_and_not_on_default():
    mfg_html = generate_dashboard_html(_load_case('cra02_inventory_exposure')['state'])
    assert 'Inventory recovery — manufacturer view' in mfg_html
    assert 'id="inventoryRecoveryPanel"' in mfg_html
    assert mfg_html.find('id="inventoryRecoveryPanel"') < mfg_html.find('id="statsBar"')
    assert 'Screening only; not a legal approval.' in mfg_html
    assert 'Proposed ask — not from the contract' in mfg_html

    default_html = generate_dashboard_html({
        'key_clauses': '', 'risk_assessment_report': '', 'recommended_actions': '',
    })
    assert 'inventoryRecoveryPanel' not in default_html
    assert 'inventoryRecovery' not in _contract_data(default_html)

    missing_type = generate_dashboard_html({
        'key_clauses_data': [], 'risk_assessment_data': [], 'recommended_actions': '',
    })
    assert 'inventoryRecoveryPanel' not in missing_type


def test_ac6_protected_hides_proposed_ask():
    html = generate_dashboard_html(_load_case('cra02_inventory_protected')['state'])
    start = html.find('id="inventoryRecoveryPanel"')
    assert start != -1
    section_start = html.rfind('<section', 0, start)
    section_end = html.find('</section>', start) + len('</section>')
    panel = html[section_start:section_end]
    assert 'Customer commitment stated' in panel
    assert 'Proposed ask — not from the contract' not in panel


def test_ac6_xss_escaped_in_panel_and_data_island():
    payload = '<script>alert(1)</script>'
    state = _empty_mfg_state(
        contract_text=(
            f'Customer has no obligation to purchase excess and obsolete '
            f'inventory {payload}.'
        ),
    )
    html = generate_dashboard_html(state)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
    island = _contract_data(html)
    quote = island['inventoryRecovery']['topics'][0]['quotes'][0]['text']
    assert payload in quote
    assert '\\u003cscript\\u003e' in html or '&lt;script&gt;' in html


def test_ac6_csp_and_inline_script_byte_identical_to_template():
    with open(HTML_PATH, encoding='utf-8') as handle:
        template = handle.read()
    html = generate_dashboard_html(_load_case('cra02_inventory_exposure')['state'])
    assert _csp_meta(html) == _csp_meta(template)
    assert _inline_script(html) == _inline_script(template)
    assert hashlib.sha256(_inline_script(template).encode()).hexdigest() == (
        hashlib.sha256(_inline_script(html).encode()).hexdigest()
    )


def test_ac6_truncated_warning_only_when_true():
    base = _load_case('cra02_inventory_missing')['state']
    with_flag = dict(base, local_llm={'truncated': True})
    without_flag = dict(base, local_llm={'truncated': False})
    assert 'Contract text was truncated' in generate_dashboard_html(with_flag)
    assert 'Contract text was truncated' not in generate_dashboard_html(without_flag)
    assert 'Contract text was truncated' not in generate_dashboard_html(base)


def test_ac6_unavailable_when_playbook_lacks_inventory_recovery(monkeypatch):
    monkeypatch.setattr(gd, 'load_playbook', lambda contract_type='default': {
        'version': 'test',
        'entries': [],
    })
    html = generate_dashboard_html(_empty_mfg_state(contract_text='Hello.'))
    assert 'Inventory recovery check unavailable.' in html
    data = _contract_data(html)
    assert data['inventoryRecovery']['unavailable'] is True


def test_ac6_panel_does_not_embed_full_contract_text():
    long_text = (
        'Preamble that must not appear in the dashboard body. '
        'Customer has no obligation to purchase excess and obsolete inventory. '
        'Trailing confidential appendix that must not appear either.'
    )
    html = generate_dashboard_html(_empty_mfg_state(contract_text=long_text))
    assert 'Preamble that must not appear' not in html
    assert 'Trailing confidential appendix' not in html
    assert 'Customer has no obligation to purchase excess and obsolete inventory.' in html


def test_inject_requires_main_element():
    with pytest.raises(ValueError, match='main element'):
        inject_inventory_recovery_panel(
            '<html></html>',
            {'inventoryRecovery': {'unavailable': True, 'message': 'x'}},
        )


# --- CRA-02-AC7: existing scores + audit count unchanged --------------------

def test_ac7_manufacturing_msa_scores_and_audit_count_unchanged(tmp_path):
    case = _load_case('manufacturing_msa')
    state = case['state']
    data = build_contract_data(state)
    assert data['weightedRiskScore'] == 8.0
    assert [r['score'] for r in data['riskAssessment']] == [9, 9, 5]
    assert [r['band'] for r in data['riskAssessment']] == ['Walk', 'Walk', 'Negotiate']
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


def test_ac7_generate_dashboard_stays_standalone():
    source = open(os.path.join(ROOT, 'generate_dashboard.py'), encoding='utf-8').read()
    assert 'import calibration' not in source
    assert 'from calibration' not in source
    assert 'import local_llm' not in source
    assert 'from local_llm' not in source
    assert 'import tests' not in source
    assert 'from tests' not in source


# --- CRA-02-AC8 helpers: format panel escaping / harness wiring -------------

def test_format_panel_escapes_angle_brackets():
    panel = format_inventory_recovery_panel({
        'unavailable': False,
        'truncatedWarning': False,
        'topics': [{
            'id': 'excess_obsolete',
            'title': 'Excess and obsolete inventory',
            'status': 'Needs review',
            'quotes': [{'text': 'See <b>E&O</b> here.', 'label': 'Needs review'}],
            'proposedAsk': 'Ask <script>',
        }],
    })
    assert '<b>E&O</b>' not in panel
    assert '&lt;b&gt;E&amp;O&lt;/b&gt;' in panel
    assert '&lt;script&gt;' in panel


def test_build_inventory_recovery_none_for_non_manufacturing():
    assert build_inventory_recovery(
        {'contract_type': 'default'}, load_playbook('default'), [],
    ) is None
    assert build_inventory_recovery({}, load_playbook('default'), []) is None
