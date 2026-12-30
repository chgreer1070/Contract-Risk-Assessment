"""CRA-04 manufacturer pricing, tariff and payment screening tests (AC1–AC8)."""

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
    _PP_EXPOSURE_PHRASES,
    _PP_PROTECTION_PHRASES,
    _label_pricing_sentence,
    _pp_has_exposure,
    _pp_has_protection,
    build_contract_data,
    build_pricing_payment,
    format_pricing_payment_panel,
    generate_dashboard_html,
    inject_pricing_payment_panel,
    load_playbook,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = os.path.join(ROOT, 'golden', 'cases')
HTML_PATH = os.path.join(ROOT, 'contract_visualization.html')
MFG_PLAYBOOK = os.path.join(ROOT, 'playbooks', 'manufacturing.json')

_CSP_META_SHA256 = 'aea39af076c69d2494a6e9eecc51aae0f0c84be19108e1f6e631b102c2d69a90'
_INLINE_SCRIPT_SHA256 = '1b5d706099331a329e82b9bdae08ab02e88a2701e3ec825523e3c2971b524a58'
# Style-block body SHA-256 from main @ d0ba6b3 (AC8: no template <style> edits).
_TEMPLATE_STYLE_SHA256 = (
    'e1fc2e3d0d120c6a9cf6c3067f71a961bed33305f8bfbbc5c8bc67b8fbbb1382'
)

_EXISTING_GOLDEN_STEMS = [
    'cra02_inventory_exposure',
    'cra02_inventory_missing',
    'cra02_inventory_mixed',
    'cra02_inventory_protected',
    'cra03_demand_exposure',
    'cra03_demand_missing',
    'cra03_demand_mixed',
    'cra03_demand_protected',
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


# --- Playbook rules (In-1; required for CRA-04-AC1 goldens) -----------------

def test_ac1_manufacturing_playbook_pricing_payment_rules():
    with open(MFG_PLAYBOOK, encoding='utf-8') as handle:
        on_disk = json.load(handle)
    pb = load_playbook('manufacturing')
    assert pb['version'] == on_disk['version'] == '2026-12-28-cra04'
    assert pb['version'] != '2026-12-28-cra03'
    assert pb['version'] != '2026-12-28'
    assert len(pb['entries']) == 15
    assert [e['id'] for e in pb['entries']] == [e['id'] for e in on_disk['entries']]
    for live, saved in zip(pb['entries'], on_disk['entries'], strict=True):
        assert live == saved
    assert pb['inventoryRecovery'] == on_disk['inventoryRecovery']
    assert pb['demandCommitments'] == on_disk['demandCommitments']
    # 15 scored entries + 3 inventory + 3 demand + 3 pricing = 24 rules
    assert (
        len(pb['entries'])
        + len(pb['inventoryRecovery']['topics'])
        + len(pb['demandCommitments']['topics'])
        + len(pb['pricingPayment']['topics'])
    ) == 24

    topics = pb['pricingPayment']['topics']
    assert [t['title'] for t in topics] == [
        'Component and material cost changes',
        'Tariffs and duties',
        'Payment timing',
    ]
    assert topics[0]['id'] == 'component_cost_change'
    assert topics[0]['match'] == [
        'price adjustment', 'price adjustments', 'price increase',
        'price increases', 'cost increase', 'cost increases',
        'component price', 'component prices', 'material cost',
        'material costs', 'component cost', 'component costs',
        'raw material', 'raw materials',
        'fixed price', 'fixed prices', 'fixed pricing',
        'firm price', 'firm prices',
        'prices are fixed', 'prices shall remain fixed',
        'prices will remain fixed', 'no price increase',
        'no price increases', 'shall not increase prices',
        'may not increase prices',
    ]
    assert topics[0]['proposedAsk'] == (
        'Manufacturer may adjust prices for documented increases in '
        'component, material, labor or freight costs, on written notice, '
        'without a cap that leaves the increase with Manufacturer.'
    )
    assert topics[1]['id'] == 'tariffs_duties'
    assert topics[1]['match'] == [
        'tariff', 'tariffs', 'duty', 'duties', 'customs',
        'import tax', 'import taxes', 'trade remedy', 'trade remedies',
    ]
    assert topics[1]['proposedAsk'] == (
        'Customer bears tariffs, duties and similar trade charges imposed '
        'or increased after the quote, and prices adjust when those charges '
        'change.'
    )
    assert topics[2]['id'] == 'payment_timing'
    assert topics[2]['match'] == [
        'payment terms', 'pay each invoice', 'pay undisputed invoices',
        'invoice date', 'net 30', 'net 45', 'net 60', 'net 90', 'net 120',
        'days after the invoice', 'days of the invoice', 'days after invoice',
        'days of receipt', 'due within', 'ninety (90) days',
        'one hundred twenty (120) days', '120 days',
        'late payment', 'late payments',
        'withhold', 'withholds', 'withheld', 'withholding',
        'set off', 'set-off', 'offset', 'offsets',
        'deduction', 'deductions', 'deduct',
    ]
    assert topics[2]['proposedAsk'] == (
        'Customer pays undisputed invoices within forty-five (45) days of '
        'the invoice date, late amounts accrue interest, and Manufacturer '
        'may suspend shipments for undisputed overdue amounts after notice.'
    )


# --- CRA-04-AC1..AC4: four golden cases (cuts numbering) --------------------
# AC1 exposure, AC2 protected, AC3 missing, AC4 mixed.

@pytest.mark.parametrize('stem', [
    'cra04_pricing_exposure',
    'cra04_pricing_protected',
    'cra04_pricing_missing',
    'cra04_pricing_mixed',
])
def test_ac1_to_ac4_golden_pricing_cases(stem):
    case = _load_case(stem)
    data = build_contract_data(case['state'])
    want = case['expect']['pricingPayment']
    got = data['pricingPayment']
    assert got['unavailable'] is False
    assert [t['status'] for t in got['topics']] == [
        t['status'] for t in want['topics']
    ]
    for actual, expected in zip(got['topics'], want['topics'], strict=True):
        labels = [q['label'] for q in actual['quotes']]
        assert sorted(labels) == sorted(expected['quoteLabels'])
        assert bool(actual.get('proposedAsk')) is expected['hasProposedAsk']


@pytest.mark.parametrize('phrase', list(_PP_EXPOSURE_PHRASES['component_cost_change']))
def test_ac1_every_component_cost_exposure_phrase(phrase):
    sentence = f'Any component price clause stating {phrase} applies here.'
    assert _pp_has_exposure(sentence, 'component_cost_change')
    assert _label_pricing_sentence(sentence, 'component_cost_change') == (
        'Manufacturer exposure'
    )


@pytest.mark.parametrize('phrase', list(_PP_EXPOSURE_PHRASES['tariffs_duties']))
def test_ac1_every_tariff_exposure_phrase(phrase):
    sentence = f'Regarding tariffs, {phrase} under this agreement.'
    assert _pp_has_exposure(sentence, 'tariffs_duties')
    assert _label_pricing_sentence(sentence, 'tariffs_duties') == (
        'Manufacturer exposure'
    )


@pytest.mark.parametrize('phrase', list(_PP_EXPOSURE_PHRASES['payment_timing']))
def test_ac1_every_payment_exposure_phrase(phrase):
    sentence = f'The payment terms include {phrase} for invoices.'
    assert _pp_has_exposure(sentence, 'payment_timing')
    assert _label_pricing_sentence(sentence, 'payment_timing') == (
        'Manufacturer exposure'
    )


@pytest.mark.parametrize('phrase', list(_PP_PROTECTION_PHRASES['component_cost_change']))
def test_ac2_every_component_cost_protection_phrase(phrase):
    sentence = f'{phrase} documented component price increases.'
    if phrase.endswith('through to Customer'):
        # A pass-through with no subject has no party bound to it (design R35).
        assert _label_pricing_sentence(sentence, 'component_cost_change') == 'Needs review'
        verb = 'shall be ' if phrase.startswith('passed') else ''
        sentence = f'Documented component price increases {verb}{phrase}.'
    assert _pp_has_protection(sentence, 'component_cost_change')
    assert _label_pricing_sentence(sentence, 'component_cost_change') == (
        'Customer commitment'
    )


@pytest.mark.parametrize('phrase', list(_PP_PROTECTION_PHRASES['tariffs_duties']))
def test_ac2_every_tariff_protection_phrase(phrase):
    sentence = f'{phrase} all tariffs after the quote.'
    if phrase.endswith('through to Customer'):
        assert _label_pricing_sentence(sentence, 'tariffs_duties') == 'Needs review'
        verb = 'shall be ' if phrase.startswith('passed') else ''
        sentence = f'All tariffs after the quote {verb}{phrase}.'
    assert _pp_has_protection(sentence, 'tariffs_duties')
    assert _label_pricing_sentence(sentence, 'tariffs_duties') == (
        'Customer commitment'
    )


@pytest.mark.parametrize('phrase', list(_PP_PROTECTION_PHRASES['payment_timing']))
def test_ac2_every_payment_protection_phrase(phrase):
    sentence = f'Payment terms state {phrase} for undisputed invoices.'
    assert _pp_has_protection(sentence, 'payment_timing')
    assert _label_pricing_sentence(sentence, 'payment_timing') == (
        'Customer commitment'
    )


def test_ac2_manufacturer_may_adjust_not_caught_by_may_not_exclusion():
    sentence = 'Manufacturer may adjust component prices after written notice.'
    assert _pp_has_protection(sentence, 'component_cost_change')
    assert _label_pricing_sentence(sentence, 'component_cost_change') == (
        'Customer commitment'
    )


def test_ac1_curly_apostrophe_matches_but_display_keeps_original():
    # Curly apostrophe in Manufacturer's (U+2019)
    sentence = (
        "Price increases are absorbed at Manufacturer\u2019s cost."
    )
    state = _empty_mfg_state(contract_text=sentence)
    topic = build_contract_data(state)['pricingPayment']['topics'][0]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['text'] == sentence
    assert '\u2019' in topic['quotes'][0]['text']


def test_both_exposure_and_protection_is_needs_review_label():
    sentence = (
        'Customer shall bear tariffs and Manufacturer shall bear tariffs.'
    )
    assert _label_pricing_sentence(sentence, 'tariffs_duties') == 'Needs review'


def test_protection_with_exclusion_word_is_needs_review():
    state = _empty_mfg_state(
        contract_text=(
            'Customer shall bear material cost increases unless Manufacturer '
            'agrees otherwise.'
        ),
    )
    topic = build_contract_data(state)['pricingPayment']['topics'][0]
    assert topic['status'] == 'Needs review'
    assert topic['quotes'][0]['label'] == 'Needs review'


_AC1_EXPOSURE_SENTENCES = (
    'Component prices are fixed for the term.',
    'Manufacturer shall bear all tariffs after the quote.',
    'Payment terms are net 90 from the invoice date.',
)
_AC2_PROTECTED_SENTENCES = (
    'Customer shall bear documented component price increases.',
    'Customer shall pay all tariffs and duties.',
    'Customer shall pay each invoice within thirty (30) days.',
)
_AC4_MIXED_SENTENCE = (
    'Customer shall pay each undisputed invoice within thirty (30) days '
    'after the invoice date, and Manufacturer shall bear tariffs.'
)


def test_ac1_exact_exposure_sentences_are_in_fixture_and_classify():
    case = _load_case('cra04_pricing_exposure')
    text = case['state']['contract_text']
    data = build_contract_data(case['state'])
    topics = {t['id']: t for t in data['pricingPayment']['topics']}
    for sentence, topic_id in zip(
        _AC1_EXPOSURE_SENTENCES,
        ('component_cost_change', 'tariffs_duties', 'payment_timing'),
        strict=True,
    ):
        assert sentence in text
        quotes = {q['text']: q['label'] for q in topics[topic_id]['quotes']}
        assert quotes[sentence] == 'Manufacturer exposure'
        assert topics[topic_id]['status'] == 'Exposure — negotiate before signing'


def test_ac2_exact_protected_sentences_are_in_fixture_and_classify():
    case = _load_case('cra04_pricing_protected')
    text = case['state']['contract_text']
    data = build_contract_data(case['state'])
    topics = {t['id']: t for t in data['pricingPayment']['topics']}
    for sentence, topic_id in zip(
        _AC2_PROTECTED_SENTENCES,
        ('component_cost_change', 'tariffs_duties', 'payment_timing'),
        strict=True,
    ):
        assert sentence in text
        quotes = {q['text']: q['label'] for q in topics[topic_id]['quotes']}
        assert quotes[sentence] == 'Customer commitment'
        assert topics[topic_id]['status'] == 'Customer commitment stated'
        assert 'proposedAsk' not in topics[topic_id]


def test_ac4_exact_mixed_sentence_is_in_fixture():
    case = _load_case('cra04_pricing_mixed')
    assert _AC4_MIXED_SENTENCE in case['state']['contract_text']


def test_ac4_invoice_payment_does_not_protect_tariffs():
    sentence = (
        'Customer shall pay each undisputed invoice within thirty (30) days '
        'after the invoice date, and Manufacturer shall bear tariffs.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    payment = data['pricingPayment']['topics'][2]
    tariffs = data['pricingPayment']['topics'][1]
    assert payment['status'] == 'Customer commitment stated'
    assert payment['quotes'][0]['label'] == 'Customer commitment'
    assert tariffs['status'] == 'Exposure — negotiate before signing'
    assert tariffs['quotes'][0]['label'] == 'Manufacturer exposure'
    assert tariffs.get('proposedAsk')
    assert 'proposedAsk' not in payment


def test_customer_shall_pay_all_tariffs_is_commitment():
    sentence = 'Customer shall pay all tariffs and duties.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    tariffs = data['pricingPayment']['topics'][1]
    assert tariffs['status'] == 'Customer commitment stated'
    assert tariffs['quotes'][0]['label'] == 'Customer commitment'
    assert 'proposedAsk' not in tariffs


def test_comma_separated_tariff_payment_still_counts_as_protection():
    sentence = 'Customer shall pay, when assessed, all tariffs and duties.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    tariffs = data['pricingPayment']['topics'][1]
    assert tariffs['status'] == 'Customer commitment stated'
    assert tariffs['quotes'][0]['label'] == 'Customer commitment'


def test_listed_component_prices_are_not_cost_increase_protection():
    sentence = 'Customer shall pay the component prices listed in Schedule A.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][0]
    assert topic['status'] != 'Customer commitment stated'
    assert topic['quotes'][0]['label'] != 'Customer commitment'
    assert topic.get('proposedAsk')


@pytest.mark.parametrize('sentence', [
    'Late payment interest is waived.',
    'There is no late payment interest.',
    'Customer pays without interest on overdue amounts for late payment.',
    'Late payment shall not accrue interest.',
])
def test_waived_or_negated_late_payment_interest_is_not_protection(sentence):
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] != 'Customer commitment stated'
    assert all(q['label'] != 'Customer commitment' for q in topic['quotes'])
    assert topic.get('proposedAsk')


@pytest.mark.parametrize('sentence', [
    'Customer may withhold payment of disputed amounts.',
    'Customer may set off amounts owed by Manufacturer.',
    'Customer may offset disputed sums.',
    'Customer may deduct amounts from sums otherwise due.',
])
def test_standalone_withholding_or_setoff_is_payment_exposure(sentence):
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert [q['text'] for q in topic['quotes']] == [sentence]
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


def test_net_30_plus_standalone_withhold_keeps_exposure_quote():
    text = (
        'Payment terms are net 30. '
        'Customer may withhold payment of disputed amounts.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=text))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Conflicting terms — review before signing'
    labels = {q['text']: q['label'] for q in topic['quotes']}
    assert labels['Payment terms are net 30.'] == 'Customer commitment'
    assert labels['Customer may withhold payment of disputed amounts.'] == (
        'Manufacturer exposure'
    )
    assert topic.get('proposedAsk')


def test_invoice_pay_plus_annual_cost_review_is_not_cost_protection():
    sentence = (
        'Customer shall pay invoices, and the parties shall review material '
        'cost increases annually.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][0]
    assert topic['status'] != 'Customer commitment stated'
    assert all(q['label'] != 'Customer commitment' for q in topic['quotes'])
    assert topic.get('proposedAsk')


def test_negated_setoff_right_is_not_payment_exposure():
    sentence = 'Customer shall have no right of set-off against invoices.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Customer commitment stated'
    assert topic['quotes'][0]['label'] == 'Customer commitment'
    assert 'proposedAsk' not in topic


def test_negated_setoff_with_net_30_stays_payment_commitment():
    text = (
        'Payment terms are net 30. '
        'Customer shall have no right of set-off against invoices.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=text))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Customer commitment stated'
    labels = {q['text']: q['label'] for q in topic['quotes']}
    assert labels['Payment terms are net 30.'] == 'Customer commitment'
    assert labels[
        'Customer shall have no right of set-off against invoices.'
    ] == 'Customer commitment'
    assert 'proposedAsk' not in topic


def test_customer_shall_bear_all_taxes_and_duties_is_commitment():
    sentence = 'Customer shall bear all taxes and duties.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    tariffs = data['pricingPayment']['topics'][1]
    assert tariffs['status'] == 'Customer commitment stated'
    assert tariffs['quotes'][0]['label'] == 'Customer commitment'
    assert 'proposedAsk' not in tariffs


def test_dispute_deadline_is_not_payment_protection():
    sentence = (
        'Customer may dispute an invoice within thirty (30) days of the '
        'invoice date.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] != 'Customer commitment stated'
    assert all(q['label'] != 'Customer commitment' for q in topic['quotes'])
    assert topic.get('proposedAsk')


def test_adjust_delivery_schedules_is_not_cost_protection():
    sentence = (
        'Manufacturer may adjust delivery schedules following material '
        'cost increases.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][0]
    assert topic['status'] != 'Customer commitment stated'
    assert all(q['label'] != 'Customer commitment' for q in topic['quotes'])
    assert topic.get('proposedAsk')


def test_standalone_fixed_price_clause_is_component_cost_exposure():
    text = (
        'Customer shall bear documented material cost increases. '
        'Prices shall remain fixed for the term.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=text))
    topic = data['pricingPayment']['topics'][0]
    assert topic['status'] == 'Conflicting terms — review before signing'
    labels = {q['text']: q['label'] for q in topic['quotes']}
    assert labels['Customer shall bear documented material cost increases.'] == (
        'Customer commitment'
    )
    assert labels['Prices shall remain fixed for the term.'] == (
        'Manufacturer exposure'
    )
    assert topic.get('proposedAsk')


def test_fixed_pricing_for_the_term_is_component_cost_exposure():
    sentence = 'The contract uses fixed pricing for the term.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][0]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


def test_negated_setoff_plus_withhold_keeps_payment_exposure():
    sentence = (
        'Customer shall have no right of set-off, but Customer may withhold '
        'payment of disputed amounts.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


def test_qualified_no_setoff_carveout_is_payment_exposure():
    sentence = (
        'Customer shall have no right of set-off except for amounts owed '
        'by Manufacturer.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


def test_extended_due_within_window_conflicts_with_net_30():
    text = (
        'Payment terms are net 30. '
        'Payment is due within ninety (90) days of receipt.'
    )
    data = build_contract_data(_empty_mfg_state(contract_text=text))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Conflicting terms — review before signing'
    labels = {q['text']: q['label'] for q in topic['quotes']}
    assert labels['Payment terms are net 30.'] == 'Customer commitment'
    assert labels[
        'Payment is due within ninety (90) days of receipt.'
    ] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


def test_numeric_due_within_sixty_days_is_payment_exposure():
    sentence = 'Payment is due within 60 days of receipt.'
    data = build_contract_data(_empty_mfg_state(contract_text=sentence))
    topic = data['pricingPayment']['topics'][2]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['label'] == 'Manufacturer exposure'
    assert topic.get('proposedAsk')


# --- CRA-04-AC5: non-manufacturing / fallback / independence ----------------

def test_ac5_1_default_contract_type_has_no_pricing_panel():
    html = generate_dashboard_html({
        'contract_type': 'default',
        'key_clauses': '', 'risk_assessment_report': '', 'recommended_actions': '',
    })
    assert 'pricingPaymentPanel' not in html
    assert 'pricingPayment' not in _contract_data(html)


def test_ac5_2_missing_contract_type_has_no_pricing_panel():
    html = generate_dashboard_html({
        'key_clauses_data': [], 'risk_assessment_data': [], 'recommended_actions': '',
    })
    assert 'pricingPaymentPanel' not in html
    assert 'pricingPayment' not in _contract_data(html)


def test_ac5_3_unavailable_when_playbook_lacks_pricing_payment(monkeypatch):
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
        'demandCommitments': {
            'topics': [{
                'id': 'forecast_commitment',
                'title': 'Forecast commitments',
                'match': ['forecast'],
                'proposedAsk': 'Ask',
            }],
        },
    })
    html = generate_dashboard_html(_empty_mfg_state(
        contract_text=(
            'Customer has no obligation to purchase excess inventory. '
            'All forecasts are non-binding.'
        ),
    ))
    assert 'Pricing, tariff and payment check unavailable.' in html
    data = _contract_data(html)
    assert data['pricingPayment']['unavailable'] is True
    assert data['inventoryRecovery']['unavailable'] is False
    assert data['demandCommitments']['unavailable'] is False


def test_ac5_4_demand_unavailable_leaves_pricing_independent(monkeypatch):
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
        'pricingPayment': {
            'topics': [{
                'id': 'component_cost_change',
                'title': 'Component and material cost changes',
                'match': ['component price', 'component prices'],
                'proposedAsk': 'Ask',
            }],
        },
    })
    html = generate_dashboard_html(_empty_mfg_state(
        contract_text='Component prices are fixed for the term.',
    ))
    assert 'Forecast and order commitment check unavailable.' in html
    data = _contract_data(html)
    assert data['demandCommitments']['unavailable'] is True
    assert data['pricingPayment']['unavailable'] is False
    assert data['pricingPayment']['topics'][0]['status'] == (
        'Exposure — negotiate before signing'
    )


def test_ac5_5_extracted_clauses_fallback_with_section():
    state = _empty_mfg_state(
        key_clauses_data=[{
            'clauseType': 'Pricing',
            'section': 'Section 5.1',
            'extractedClause': 'Component prices are fixed for the term.',
            'summary': 'Fixed component prices.',
        }],
    )
    data = build_contract_data(state)
    pp = data['pricingPayment']
    assert pp['sourceLabel'] == 'Based on extracted clauses only.'
    topic = pp['topics'][0]
    assert topic['status'] == 'Exposure — negotiate before signing'
    assert topic['quotes'][0]['section'] == 'Section 5.1'


def test_ac5_6_classification_note_when_no_text_at_all():
    data = build_contract_data(_empty_mfg_state())
    assert data['pricingPayment']['note'] == 'No contract text available.'
    assert all(
        t['status'] == 'Not found — check before signing'
        for t in data['pricingPayment']['topics']
    )


# --- CRA-04-AC6: regression on existing goldens + manufacturing_msa ---------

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
    if 'demandCommitments' in exp:
        got = data['demandCommitments']
        want = exp['demandCommitments']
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
    assert 'pricingPayment' in data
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


# --- CRA-04-AC7: panel, CSP, XSS, truncation, non-embedding -----------------

def test_pricing_panel_reuses_demand_commitments_classes_without_style_edits():
    with open(HTML_PATH, encoding='utf-8') as handle:
        template = handle.read()
    assert '.pricing-payment-panel' not in template
    assert re.search(
        r'\.demand-commitments-panel\s*\{[^}]*grid-column:\s*1\s*/\s*-1',
        template,
    )
    html = generate_dashboard_html(_load_case('cra04_pricing_exposure')['state'])
    start = html.find('id="pricingPaymentPanel"')
    assert start != -1
    section_start = html.rfind('<section', 0, start)
    section_end = html.find('</section>', start) + len('</section>')
    panel = html[section_start:section_end]
    assert 'class="card demand-commitments-panel"' in panel
    assert 'pricing-payment-' not in panel


def test_ac7_panel_position_after_demand_above_stats():
    html = generate_dashboard_html(_load_case('cra04_pricing_exposure')['state'])
    assert 'Pricing, tariffs and payment — manufacturer view' in html
    assert 'id="pricingPaymentPanel"' in html
    assert 'id="demandCommitmentsPanel"' in html
    assert 'id="inventoryRecoveryPanel"' in html
    inv = html.find('id="inventoryRecoveryPanel"')
    dem = html.find('id="demandCommitmentsPanel"')
    price = html.find('id="pricingPaymentPanel"')
    stats = html.find('id="statsBar"')
    assert inv < dem < price < stats
    assert 'Screening only; not a legal approval.' in html
    assert 'Proposed ask — not from the contract' in html


def test_ac7_protected_hides_proposed_ask():
    html = generate_dashboard_html(_load_case('cra04_pricing_protected')['state'])
    start = html.find('id="pricingPaymentPanel"')
    assert start != -1
    section_start = html.rfind('<section', 0, start)
    section_end = html.find('</section>', start) + len('</section>')
    panel = html[section_start:section_end]
    assert 'Customer commitment stated' in panel
    assert 'Proposed ask — not from the contract' not in panel


def test_ac7_xss_escaped_in_panel_and_data_island():
    payload = '<script>alert(1)</script>'
    state = _empty_mfg_state(
        contract_text=(
            f'Component prices are fixed {payload}.'
        ),
    )
    html = generate_dashboard_html(state)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
    island = _contract_data(html)
    quote = island['pricingPayment']['topics'][0]['quotes'][0]['text']
    assert payload in quote


def test_ac7_csp_and_inline_script_sha256_match_baseline():
    with open(HTML_PATH, encoding='utf-8') as handle:
        template = handle.read()
    html = generate_dashboard_html(_load_case('cra04_pricing_exposure')['state'])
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


def test_ac7_template_style_block_unchanged_from_d0ba6b3():
    # Compare against the pinned d0ba6b3 style-body hash — CI shallow clones
    # do not have the baseline commit object available for `git show`.
    current = open(HTML_PATH, encoding='utf-8').read()
    match = re.search(r'<style>(.*?)</style>', current, re.DOTALL)
    assert match, 'template <style> block missing'
    assert hashlib.sha256(match.group(1).encode()).hexdigest() == (
        _TEMPLATE_STYLE_SHA256
    )


def test_ac7_truncated_warning_only_when_true():
    base = _load_case('cra04_pricing_missing')['state']
    with_flag = dict(base, local_llm={'truncated': True})
    without_flag = dict(base, local_llm={'truncated': False})
    truncated = (
        'Contract text was truncated; pricing, tariff and payment terms '
        'may be in the unread portion.'
    )
    assert truncated in generate_dashboard_html(with_flag)
    assert truncated not in generate_dashboard_html(without_flag)
    assert truncated not in generate_dashboard_html(base)


def test_ac7_panel_does_not_embed_full_contract_text():
    long_text = (
        'Preamble that must not appear in the dashboard body. '
        'Component prices are fixed for the term. '
        'Trailing confidential appendix that must not appear either.'
    )
    html = generate_dashboard_html(_empty_mfg_state(contract_text=long_text))
    assert 'Preamble that must not appear' not in html
    assert 'Trailing confidential appendix' not in html
    assert 'Component prices are fixed for the term.' in html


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
        inject_pricing_payment_panel(
            '<html><main class="dashboard"></main></html>',
            {'pricingPayment': {'unavailable': True, 'message': 'x'}},
        )


def test_format_panel_escapes_angle_brackets():
    panel = format_pricing_payment_panel({
        'unavailable': False,
        'truncatedWarning': False,
        'topics': [{
            'id': 'component_cost_change',
            'title': 'Component and material cost changes',
            'status': 'Needs review',
            'quotes': [{'text': 'See <b>price increase</b> here.', 'label': 'Needs review'}],
            'proposedAsk': 'Ask <script>',
        }],
    })
    assert '<b>price increase</b>' not in panel
    assert '&lt;b&gt;price increase&lt;/b&gt;' in panel
    assert '&lt;script&gt;' in panel


def test_build_pricing_payment_none_for_non_manufacturing():
    assert build_pricing_payment(
        {'contract_type': 'default'}, load_playbook('default'), [],
    ) is None
    assert build_pricing_payment({}, load_playbook('default'), []) is None
