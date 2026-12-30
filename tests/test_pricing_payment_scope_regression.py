"""Independent CRA-04 regression: synthetic clauses and positive controls."""
import html

import pytest

from generate_dashboard import (
    _PP_LABEL_COMMITMENT,
    _PP_LABEL_EXPOSURE,
    _PP_LABEL_NEEDS_REVIEW,
    _PP_PROPOSED_ASK_LABEL,
    _PP_STATUS_COMMITMENT,
    _PP_STATUS_CONFLICTING,
    _PP_STATUS_EXPOSURE,
    _PP_STATUS_NEEDS_REVIEW,
    build_contract_data,
    format_pricing_payment_panel,
)


@pytest.mark.parametrize("sentence,index,expected", [
    ("Payment terms are net 30. Manufacturer shall deliver products within 60 days of receipt of the purchase order.", 2, _PP_STATUS_COMMITMENT),
    ("Payment terms are net 30. Payment is due within 60 days of receipt.", 2, _PP_STATUS_CONFLICTING),
    ("Manufacturer shall have no right of set-off against amounts owed to Customer.", 2, _PP_STATUS_NEEDS_REVIEW),
    ("Customer shall have no right of set-off against invoices.", 2, _PP_STATUS_COMMITMENT),
    ("Customer shall bear material cost increases limited to 3% per year.", 0, _PP_STATUS_NEEDS_REVIEW),
    ("Customer shall bear documented material cost increases.", 0, _PP_STATUS_COMMITMENT),
    ("All material cost savings shall be passed through to Customer.", 0, _PP_STATUS_NEEDS_REVIEW),
    ("All documented material cost increases shall be passed through to Customer.", 0, _PP_STATUS_COMMITMENT),
    ("Material cost changes pass through to Customer.", 0, _PP_STATUS_COMMITMENT),
    ("Customer shall pay invoices within thirty (30) days, and Manufacturer shall deliver within 90 days of receipt.", 2, _PP_STATUS_COMMITMENT),
    ("Customer shall bear material cost increases subject to a maximum of 3%.", 0, _PP_STATUS_NEEDS_REVIEW),
], ids=["delivery","conflict","wrong-party","customer-no-setoff","cap","increase","savings",
        "pass-through","symmetric-changes","same-sentence-delivery","maximum"])
def test_pricing_payment_scope(sentence,index,expected):
    state = dict(contract_type="manufacturing", key_clauses_data=[], risk_assessment_data=[],
                 recommended_actions="", contract_text=sentence)
    topic = build_contract_data(state)["pricingPayment"]["topics"][index]
    assert topic["status"] == expected
    assert bool(topic.get("proposedAsk")) == (expected != _PP_STATUS_COMMITMENT)
    assert all(q["text"] in sentence for q in topic["quotes"])


# --- Review-finding residuals and controls, asserted by topic id --------------
# Every case pins the exact quotes and labels, the status, the ask, and the
# rendered panel. An empty quote map means the sentence must not be selected.

_COST = "component_cost_change"
_PAY = "payment_timing"
_NET30 = "Payment terms are net 30."
_C, _R, _E = _PP_LABEL_COMMITMENT, _PP_LABEL_NEEDS_REVIEW, _PP_LABEL_EXPOSURE


def _topic(topic_id, **state):
    base = dict(contract_type="manufacturing", key_clauses_data=[], risk_assessment_data=[],
                recommended_actions="")
    topics = build_contract_data({**base, **state})["pricingPayment"]["topics"]
    return next(t for t in topics if t["id"] == topic_id)


def _assert_topic(topic_id, text, status, quotes):
    topic = _topic(topic_id, contract_text=text)
    assert {q["text"]: q["label"] for q in topic["quotes"]} == quotes
    assert topic["status"] == status
    assert bool(topic.get("proposedAsk")) == (status != _PP_STATUS_COMMITMENT)
    panel = format_pricing_payment_panel(
        {"unavailable": False, "truncatedWarning": False, "topics": [topic]})
    assert html.escape(status) in panel
    assert (_PP_PROPOSED_ASK_LABEL in panel) == (status != _PP_STATUS_COMMITMENT)
    for quote in quotes:
        assert html.escape(quote) in panel


# Finding 1: a long window is payment exposure only when it governs payment.

@pytest.mark.parametrize("other", [
    "Manufacturer shall deliver products within 60 days of receipt of payment.",
    "Within 60 days of receipt of payment, Manufacturer shall deliver products.",
    "Manufacturer shall deliver products within 60 days of receipt of Customer's payment.",
    "Manufacturer shall give notice within 90 days of receipt of the purchase order.",
], ids=["delivery-after-payment", "fronted-window", "possessive-payment", "notice"])
def test_nonpayment_window_leaves_net_30_clean(other):
    _assert_topic(_PAY, f"{_NET30} {other}", _PP_STATUS_COMMITMENT, {_NET30: _C})


@pytest.mark.parametrize("sentence", [
    "Customer may dispute payment within ninety (90) days.",
    "Within ninety (90) days, Customer may dispute payment.",
    "Payment disputes must be raised within 60 days of receipt.",
    "Customer may dispute an invoice within ninety (90) days of receipt.",
], ids=["dispute-payment", "fronted-dispute", "dispute-noun", "dispute-invoice"])
def test_dispute_window_is_review_evidence_not_exposure(sentence):
    _assert_topic(_PAY, sentence, _PP_STATUS_NEEDS_REVIEW, {sentence: _R})


@pytest.mark.parametrize("sentence", [
    "Payment is due within ninety (90) days of receipt.",
    "Payment is due within 60 days after delivery.",
    "Payment for delivered products is due within 60 days of receipt.",
    "Payment shall be made within 90 days of receipt.",
    "Customer shall pay each invoice within 60 days of receipt.",
    "Customer shall pay all invoices not in dispute within 60 days of receipt.",
    "Within 60 days of receipt, Customer shall pay each invoice.",
    "Within 60 days of receipt of the invoice, payment is due.",
    "Customer shall provide payment within sixty (60) days of receipt.",
    "Customer shall pay Manufacturer within 60 days of receipt of payment from its customer.",
    "Customer shall process payment within 60 days of receipt.",
    "Customer shall wire the full payment within 60 days of receipt.",
    "Customer shall arrange for payment within 60 days of receipt.",
    "Payments must be wired within 75 days of receipt.",
    "Late payments may run 120 days after invoice without default.",
    "Invoices are payable within 75 days of receipt.",
    "Payment terms are 120 days.",
])
def test_real_long_payment_window_stays_exposure(sentence):
    _assert_topic(_PAY, sentence, _PP_STATUS_EXPOSURE, {sentence: _E})


def test_long_payment_window_still_conflicts_with_net_30():
    other = "Payment is due within 60 days after delivery."
    _assert_topic(_PAY, f"{_NET30} {other}", _PP_STATUS_CONFLICTING, {_NET30: _C, other: _E})


def test_payment_clause_with_separate_delivery_clause_stays_commitment():
    sentence = ("Customer shall pay invoices within thirty (30) days, and Manufacturer "
                "shall deliver within 90 days of receipt.")
    _assert_topic(_PAY, sentence, _PP_STATUS_COMMITMENT, {sentence: _C})


# Finding 2: a set-off prohibition protects only when it binds Customer.

@pytest.mark.parametrize("sentence", [
    "Customer shall acknowledge that there is no right of set-off for Manufacturer.",
    "Manufacturer shall have no right of set-off against amounts owed to Customer.",
    "There shall be no right of set-off.",
    "Customer shall have no right of set-off if the invoice is undisputed.",
], ids=["acknowledged-for-manufacturer", "manufacturer", "no-holder", "conditional"])
def test_setoff_prohibition_not_binding_customer_is_review(sentence):
    _assert_topic(_PAY, sentence, _PP_STATUS_NEEDS_REVIEW, {sentence: _R})


@pytest.mark.parametrize("sentence", [
    "Customer shall pay Supplier without set-off.",
    "Buyer shall not set off amounts due to Seller.",
    "Customer shall have no right of set-off against invoices.",
    "Customer shall have no right of set-off against amounts Manufacturer has invoiced.",
    "Customer shall, in all cases, have no right of set-off.",
    "Customer is not entitled to withhold payment.",
    "Customer shall pay all invoices when due without set-off.",
], ids=["pay-without", "buyer-not-set-off", "customer", "supplier-mentioned",
        "parenthetical", "not-entitled", "when-due"])
def test_setoff_prohibition_binding_customer_is_commitment(sentence):
    _assert_topic(_PAY, sentence, _PP_STATUS_COMMITMENT, {sentence: _C})


@pytest.mark.parametrize("sentence", [
    "Customer shall have no right of set-off, but Customer may withhold payment of disputed amounts.",
    "Customer shall have no right of set-off and may withhold payment of disputed amounts.",
    "Customer shall have no right of set-off except for amounts owed by Manufacturer.",
], ids=["separate-withhold", "shared-subject-withhold", "carve-out"])
def test_setoff_prohibition_with_surviving_right_is_exposure(sentence):
    _assert_topic(_PAY, sentence, _PP_STATUS_EXPOSURE, {sentence: _E})


def test_net_30_with_separate_customer_prohibition_is_commitment():
    other = "Customer shall pay Supplier without set-off."
    _assert_topic(_PAY, f"{_NET30} {other}", _PP_STATUS_COMMITMENT, {_NET30: _C, other: _C})


def test_wrong_party_setoff_keeps_section_reference():
    sentence = "Customer shall acknowledge that there is no right of set-off for Manufacturer."
    topic = _topic(_PAY, key_clauses_data=[{
        "clauseType": "Payment", "section": "Section 7.2",
        "extractedClause": sentence, "summary": "Set-off."}])
    assert topic["quotes"] == [{"text": sentence, "label": _R, "section": "Section 7.2"}]
    assert topic["status"] == _PP_STATUS_NEEDS_REVIEW
    assert topic["proposedAsk"]


# Finding 3: a limit withholds protection only when it can limit the recovery.

@pytest.mark.parametrize("sentence", [
    "Customer shall bear documented material cost increases, and Manufacturer shall provide maximum storage capacity.",
    "Customer shall bear documented material cost increases; maximum storage capacity is 500 pallets.",
    "Customer shall bear documented material cost increases.",
    "Manufacturer may adjust component prices after written notice.",
], ids=["storage-clause", "storage-semicolon", "uncapped", "price-adjustment"])
def test_uncapped_recovery_is_commitment(sentence):
    _assert_topic(_COST, sentence, _PP_STATUS_COMMITMENT, {sentence: _C})


@pytest.mark.parametrize("sentence", [
    "Customer shall reimburse Manufacturer for material cost increases to a maximum of $10,000 per year.",
    "Customer shall bear material cost increases not to exceed 3% per year.",
    "Customer shall bear material cost increases limited to 3% per year.",
    "Customer shall bear material cost increases with a ceiling of 3%.",
    "Customer shall bear material cost increases, but limited to 3% per year.",
    "Customer shall bear material cost increases, and such increases are limited to 3% per year.",
    "Customer shall bear material cost increases, and the maximum is 10,000 per year.",
    "Customer shall bear material cost increases capped at 3%.",
    "Customer shall bear material cost increases up to 3%.",
    "Customer shall bear material cost increases if Manufacturer gives notice.",
], ids=["maximum-currency", "not-to-exceed", "limited-to", "ceiling", "trailing-limit",
        "limit-own-clause", "bare-maximum-clause", "capped", "up-to", "conditional"])
def test_limited_or_conditional_recovery_is_review(sentence):
    _assert_topic(_COST, sentence, _PP_STATUS_NEEDS_REVIEW, {sentence: _R})


# Finding 4: pass-through protects only when cost increases are what is passed.

@pytest.mark.parametrize("sentence", [
    "All savings from material cost changes shall be passed through to Customer.",
    "All material cost savings shall be passed through to Customer.",
    "All component cost reductions are passed through to Customer.",
    "Manufacturer shall pass through to Customer all savings from material cost changes.",
    "Material cost changes resulting in savings shall be passed through to Customer.",
    "The parties shall review material cost increases annually, and all savings shall be passed through to Customer.",
    "The parties shall review material cost increases annually and all savings shall be passed through to Customer.",
], ids=["savings-from-changes", "savings", "reductions", "active-savings", "changes-saving",
        "separate-review", "shared-clause-review"])
def test_savings_only_pass_through_is_review(sentence):
    _assert_topic(_COST, sentence, _PP_STATUS_NEEDS_REVIEW, {sentence: _R})


@pytest.mark.parametrize("sentence", [
    "All additional component costs shall be passed through to Customer.",
    "Both increases and decreases in material costs shall be passed through to Customer.",
    "Material cost increases and savings shall be passed through to Customer.",
    "All documented material cost increases shall be passed through to Customer.",
    "The full amount of any material cost increase shall be passed through to Customer.",
    "Material cost increases that Manufacturer may incur shall be passed through to Customer.",
    "Manufacturer shall pass through to Customer all documented material cost increases.",
    "Material cost changes pass through to Customer.",
    "Component price changes are passed through to Customer.",
], ids=["additional-costs", "increases-and-decreases", "increases-and-savings", "increases",
        "full-amount", "relative-clause", "active-increases", "symmetric", "price-changes"])
def test_cost_increase_pass_through_is_commitment(sentence):
    _assert_topic(_COST, sentence, _PP_STATUS_COMMITMENT, {sentence: _C})
