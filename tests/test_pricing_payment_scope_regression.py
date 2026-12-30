"""Independent CRA-04 regression: synthetic clauses and positive controls."""
import html
import json
import re
from pathlib import Path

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

_COST = "component_cost_change"
_TARIFF = "tariffs_duties"
_PAY = "payment_timing"
_NET30 = "Payment terms are net 30."
_C, _R, _E = _PP_LABEL_COMMITMENT, _PP_LABEL_NEEDS_REVIEW, _PP_LABEL_EXPOSURE


# Every case pins the exact quotes and labels in order, the status, the ask, and
# the rendered panel.

def _topic(topic_id, **state):
    base = dict(contract_type="manufacturing", key_clauses_data=[], risk_assessment_data=[],
                recommended_actions="")
    topics = build_contract_data({**base, **state})["pricingPayment"]["topics"]
    matching = [t for t in topics if t["id"] == topic_id]
    assert len(matching) == 1
    return matching[0]


def _configured_ask(topic_id):
    playbook = json.loads(
        (Path(__file__).parents[1] / "playbooks" / "manufacturing.json").read_text("utf-8"))
    return next(t["proposedAsk"] for t in playbook["pricingPayment"]["topics"]
                if t["id"] == topic_id)


def _assert_panel(topic, status, quotes, ask, section=""):
    """The rendered topic shows exactly these quotes, each beside its own label."""
    panel = format_pricing_payment_panel(
        {"unavailable": False, "truncatedWarning": False, "topics": [topic]})
    suffix = f" · {section}" if section else ""
    blocks = re.findall(r"<blockquote[^>]*>(.*?)</blockquote>", panel, re.S)
    rendered = [tuple(html.unescape(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", b, re.S))
                for b in blocks]
    assert rendered == [(text, label + suffix) for text, label in quotes.items()]
    assert re.findall(r'<p class="demand-commitments-status">(.*?)</p>', panel) == [
        html.escape(status)]
    asks = re.findall(r'<p class="demand-commitments-ask">.*?</span>: (.*?)</p>', panel, re.S)
    assert asks == ([html.escape(ask)] if ask else [])
    assert (_PP_PROPOSED_ASK_LABEL in panel) == bool(ask)


def _assert_topic(topic_id, text, status, quotes):
    topic = _topic(topic_id, contract_text=text)
    # A list, not a dict: a duplicated, reordered or extra quote must fail.
    assert [(q["text"], q["label"]) for q in topic["quotes"]] == list(quotes.items())
    assert all("section" not in q for q in topic["quotes"])
    assert topic["status"] == status
    ask = None if status == _PP_STATUS_COMMITMENT else _configured_ask(topic_id)
    assert topic.get("proposedAsk") == ask
    _assert_panel(topic, status, quotes, ask)


_LABEL_STATUS = {_C: _PP_STATUS_COMMITMENT, _R: _PP_STATUS_NEEDS_REVIEW, _E: _PP_STATUS_EXPOSURE}


def _assert_single(topic_id, sentence, label):
    _assert_topic(topic_id, sentence, _LABEL_STATUS[label], {sentence: label})


_DUE_60 = "Payment is due within 60 days of receipt."


@pytest.mark.parametrize("text,topic_id,expected,quotes", [
    (f"{_NET30} Manufacturer shall deliver products within 60 days of receipt of the purchase order.",
     _PAY, _PP_STATUS_COMMITMENT, {_NET30: _C}),
    (f"{_NET30} {_DUE_60}", _PAY, _PP_STATUS_CONFLICTING, {_NET30: _C, _DUE_60: _E}),
    ("Manufacturer shall have no right of set-off against amounts owed to Customer.", _PAY, _PP_STATUS_NEEDS_REVIEW, _R),
    ("Customer shall have no right of set-off against invoices.", _PAY, _PP_STATUS_COMMITMENT, _C),
    ("Customer shall bear material cost increases limited to 3% per year.", _COST, _PP_STATUS_NEEDS_REVIEW, _R),
    ("Customer shall bear documented material cost increases.", _COST, _PP_STATUS_COMMITMENT, _C),
    ("All material cost savings shall be passed through to Customer.", _COST, _PP_STATUS_NEEDS_REVIEW, _R),
    ("All documented material cost increases shall be passed through to Customer.", _COST, _PP_STATUS_COMMITMENT, _C),
    ("Material cost changes pass through to Customer.", _COST, _PP_STATUS_COMMITMENT, _C),
    ("Customer shall pay invoices within thirty (30) days, and Manufacturer shall deliver within 90 days of receipt.",
     _PAY, _PP_STATUS_COMMITMENT, _C),
    ("Customer shall bear material cost increases subject to a maximum of 3%.", _COST, _PP_STATUS_NEEDS_REVIEW, _R),
], ids=["delivery","conflict","wrong-party","customer-no-setoff","cap","increase","savings",
        "pass-through","symmetric-changes","same-sentence-delivery","maximum"])
def test_pricing_payment_scope(text, topic_id, expected, quotes):
    _assert_topic(topic_id, text, expected, quotes if isinstance(quotes, dict) else {text: quotes})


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
    assert topic["proposedAsk"] == _configured_ask(_PAY)
    _assert_panel(topic, _PP_STATUS_NEEDS_REVIEW, {sentence: _R}, _configured_ask(_PAY), "Section 7.2")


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


# --- Step-3 review counterexamples and near neighbours ------------------------

# Timing: a deadline for something other than paying is neither promise nor exposure.

@pytest.mark.parametrize("sentence", [
    "Customer may dispute payment within thirty (30) days of receipt.",
    "Customer shall calculate payment within 60 days of receipt.",
    "Customer shall dispute any payment within thirty (30) days of receipt.",
    "Within thirty (30) days of receipt, Customer may dispute payment.",
    "Customer may dispute an invoice within forty-five (45) days of receipt.",
    "Payment disputes must be raised within thirty (30) days of receipt.",
    "Customer shall verify payment within 60 days of receipt.",
    "Customer shall schedule payment within 60 days of receipt.",
    "Customer shall approve payment within 60 days of receipt.",
    "Customer shall calculate payment within thirty (30) days of receipt.",
    "Customer shall pay invoices when due and may dispute payment within 60 days of receipt.",
    "Customer shall pay invoices when due and may dispute any invoice within ninety (90) days of receipt.",
    "Invoices must be disputed within thirty (30) days of receipt.",
    "Invoices must be properly disputed within 60 days of receipt.",
    "Customer shall object to payment within thirty (30) days of receipt.",
    "Customer has the right to challenge payment within thirty (30) days of receipt.",
    "Customer has thirty (30) days of receipt to dispute payment.",
    "Customer shall provide notice of payment within 60 days of receipt.",
    "Customer shall submit payment details within 60 days of receipt.",
    "Customer shall deliver payment records within thirty (30) days of receipt.",
    "Payment disputes shall be made within thirty (30) days of receipt.",
    "Customer may place an invoice in dispute within 60 days of receipt of the invoice.",
    "Customer shall review invoices and dispute any payment within 60 days of receipt.",
])
def test_nonpaying_deadline_is_review(sentence):
    _assert_single(_PAY, sentence, _R)


# Timing: a dispute word that only describes the invoice does not hide a long window.

@pytest.mark.parametrize("sentence", [
    "Customer shall pay an invoice in dispute within sixty (60) days of receipt.",
    "Invoices are due within 60 days.",
    "Customer shall pay any disputed invoice within 60 days of receipt.",
    "Customer shall pay invoices under dispute within 60 days of receipt.",
    "Customer shall pay invoices that are not disputed within 60 days of receipt.",
    "Customer shall pay undisputed invoices within 60 days of receipt.",
    "Customer shall pay the amount in dispute within 60 days of receipt.",
    "Customer shall pay invoices, whether or not disputed, within 60 days of receipt.",
    "Payment of disputed amounts is due within 60 days of receipt.",
    "Disputed invoices are due within 60 days of receipt.",
    "Disputed invoices shall be paid within 60 days of receipt.",
    "Customer shall settle payment within 60 days of receipt.",
    "Customer shall complete payment within 60 days of receipt.",
    "Customer shall effect payment within 60 days of receipt.",
    "Payment terms are ninety (90) days.",
    "Customer shall promptly pay, without dispute, each invoice within 60 days of receipt.",
    "Customer shall make any undisputed payment within 60 days of receipt.",
    "All sums are due within 60 days of the invoice date.",
    "Fees are due within 60 days of the invoice date.",
    "Customer shall settle all invoices within 60 days of receipt.",
    "The balance shall be paid within 60 days of receipt.",
    "Undisputed amounts are payable within 90 days of receipt.",
    "Payment shall be remitted within ninety (90) days.",
    "Payment is made within 60 days of receipt.",
    "Buyer agrees to pay within 60 days of receipt.",
    "Payment within 60 days of receipt.",
    "Payment will be issued within 60 days of receipt.",
    "Payment shall be initiated within 60 days of receipt.",
    "Payments shall be delivered within 60 days of receipt.",
    "Customer shall make payment of undisputed invoices within 60 days of receipt.",
    "Customer's payment obligation shall fall due within 60 days of receipt.",
    "Customer shall have 60 days of receipt to pay, and payment is due within 60 days.",
    "Customer shall review and pay each invoice within 60 days of receipt.",
])
def test_long_payment_deadline_is_exposure(sentence):
    _assert_single(_PAY, sentence, _E)


def test_disputed_invoice_long_window_conflicts_with_net_30():
    other = "Customer shall pay an invoice in dispute within sixty (60) days of receipt."
    _assert_topic(_PAY, f"{_NET30} {other}", _PP_STATUS_CONFLICTING, {_NET30: _C, other: _E})


def test_short_dispute_clock_beside_net_30_is_review_not_conflict():
    other = "Customer may dispute payment within thirty (30) days of receipt."
    _assert_topic(_PAY, f"{_NET30} {other}", _PP_STATUS_NEEDS_REVIEW, {_NET30: _C, other: _R})


# Timing: genuine short payment terms stay commitments.

@pytest.mark.parametrize("sentence", [
    "Customer shall pay invoices within thirty (30) days of receipt.",
    "Payment is due thirty (30) days after the invoice date.",
    "Payment is due within thirty (30) days of receipt.",
    "Customer shall pay an invoice in dispute within thirty (30) days of receipt.",
    "Invoices are payable within thirty (30) days of receipt.",
    "Customer shall pay all undisputed invoices within thirty (30) days of receipt.",
    "Payment terms are net 30, and Customer shall pay each invoice in advance.",
    "Within thirty (30) days of receipt, Customer shall pay each invoice.",
    "Payment terms are thirty (30) days from the invoice date.",
    "Customer shall pay invoices within thirty (30) days of receipt net of material cost savings passed through to Customer.",
    "Customer has thirty (30) days of receipt to pay each invoice.",
    "Payment shall be made in advance; payment terms are net 30.",
    "Payment is due upon shipment; payment terms are net 30.",
    "Payment terms: thirty (30) days of receipt.",
    "Invoices shall be paid within forty-five (45) days of receipt.",
    "Customer agrees to pay within thirty (30) days of receipt.",
    "Customer shall review and pay each invoice within thirty (30) days of receipt.",
])
def test_short_payment_deadline_is_commitment(sentence):
    _assert_single(_PAY, sentence, _C)


# Set-off: a conditional ban, or a right that is not Customer's, is review.

@pytest.mark.parametrize("sentence", [
    "Customer shall have no right of set-off if any invoice is undisputed.",
    "Customer shall pay Supplier without set-off only for invoices approved by Customer.",
    "Customer shall have no right of set-off when any invoice is undisputed.",
    "Customer shall have no right of set-off where the invoice is undisputed.",
    "Customer shall have no right of set-off for undisputed invoices only.",
    "Customer shall have no right of set-off provided that invoices are approved.",
    "Customer shall pay Supplier without set-off so long as the products conform.",
    "Manufacturer may withhold payment of amounts it owes Customer.",
    "Manufacturer has the right to set off amounts owed.",
    "In no event may Customer withhold payment.",
    "Under no circumstances shall Customer have the right to set off.",
])
def test_conditional_or_supplier_setoff_is_review(sentence):
    _assert_single(_PAY, sentence, _R)


# Set-off: a denied right or Manufacturer's own right does not undo Customer's ban.

@pytest.mark.parametrize("sentence", [
    "Customer shall have no right of set-off.",
    "Customer shall have no right of set-off and no circumstance exists in which Customer may withhold payment.",
    "Customer shall pay Supplier without set-off, and Manufacturer may withhold payment of amounts it owes Customer.",
    "Customer shall pay Supplier without set-off, if any.",
    "Customer shall have no right of set-off, and in no event may Customer withhold payment.",
    "Customer may not withhold payment.",
    "Customer shall pay Supplier without set-off and Manufacturer may withhold payment of amounts it owes Customer.",
    "Customer shall pay Supplier without set-off or deduction.",
    "Customer shall pay all amounts when due without set-off or deduction.",
])
def test_customer_ban_survives_denied_or_supplier_right(sentence):
    _assert_single(_PAY, sentence, _C)


# Set-off: a right Customer actually keeps is exposure.

@pytest.mark.parametrize("sentence", [
    "Customer may deduct disputed amounts from any invoice.",
    "Customer shall have no right of set-off, and Customer may withhold payment of disputed amounts.",
    "Customer shall have no right of set-off and may deduct disputed amounts.",
    "Customer shall not set off amounts but may withhold payment of disputed invoices.",
    "If products fail inspection, Customer may withhold payment.",
    "No later than ten days after receipt, Customer may withhold payment of disputed amounts.",
    "There is no limit on the amounts Customer may withhold.",
    "Customer has the right to set off amounts owed.",
    "Customer shall have no right of set-off, and Customer has the right to deduct disputed amounts.",
    "Customer shall have no obligation to pay late fees and may withhold payment.",
    "Payment may be withheld and Customer may set off disputed amounts.",
    "Company may withhold payment.",
    "Manufacturer agrees that Customer may withhold payment.",
    "Manufacturer shall accept that Buyer may set off disputed amounts.",
    "Manufacturer shall permit Customer to set off disputed amounts.",
    "Manufacturer shall honor Customer's right of set-off.",
    "In no event shall Customer lose its right to set off.",
    "In no event shall Customer be liable for late fees and may withhold payment.",
    "Nothing in this Agreement limits Customer's right to deduct amounts.",
    "There is no circumstance in which Manufacturer may object, and Customer may withhold payment.",
    "Customer shall have no right of set-off unless Manufacturer defaults.",
    "Customer, but not Manufacturer, may withhold payment.",
    "Manufacturer may suspend and Customer may withhold payment.",
    "If Manufacturer is in breach, Customer may withhold payment.",
    "Where Manufacturer has failed to deliver, payment may be suspended and the purchaser may withhold sums.",
    "Where Manufacturer has failed to deliver, purchaser's affiliates may withhold sums.",
    "Amounts that Manufacturer has invoiced may be deducted, and Customer may offset them.",
])
def test_live_customer_withholding_right_is_exposure(sentence):
    _assert_single(_PAY, sentence, _E)


# Cost: capped, partial, conditional, credit-only or ambiguous recovery is review.

@pytest.mark.parametrize("sentence", [
    "Customer shall bear documented material cost increases; the maximum per annum is EUR 10,000.",
    "Customer shall bear documented material cost increases; the annual maximum per contract year is ten thousand dollars.",
    "Material cost increases shall be passed through to Customer at a rate of 50%.",
    "50% of material cost increases shall be passed through to Customer.",
    "Manufacturer shall pass through to Customer 50% of material cost increases.",
    "Manufacturer shall pass through to Customer material cost increases at a rate of 50%.",
    "Material cost increases shall be passed through to Customer only with Customer's written approval.",
    "Only approved material cost increases shall be passed through to Customer.",
    "All rebates arising from material cost increases and component price changes shall be passed through to Customer.",
    "Customer shall pay invoices net of material cost savings passed through to Customer.",
    "Customer shall bear material cost increases; the ceiling per year is GBP 5,000.",
    "Customer shall bear material cost increases; an annual maximum applies.",
    "Customer shall bear material cost increases; Customer's maximum is five thousand euros per year.",
    "Customer shall bear material cost increases; Manufacturer shall apply a maximum of 3% per year.",
    "Customer shall bear material cost increases, and the parties shall observe a maximum per annum.",
    "Customer shall bear material cost increases; the maximum shall be EUR 10,000 per year.",
    "Customer shall bear material cost increases; Manufacturer shall maintain a maximum of EUR 5,000.",
    "Customer shall bear material cost increases; Customer's maximum contribution is EUR 10,000.",
    "Customer shall bear material cost increases; the maximum increase is 5%.",
    "Customer shall bear material cost increases; maximum storage and cost recovery is 5%.",
    "Customer shall bear material cost increases; storage charges are subject to a maximum of $500.",
    "Material cost increases shall be passed through to Customer at 50%.",
    "Material cost increases shall be passed through to Customer at fifty percent.",
    "Half of all material cost increases shall be passed through to Customer.",
    "One-half of material cost increases shall be passed through to Customer.",
    "A portion of material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer in part.",
    "Material cost increases shall be partially passed through to Customer.",
    "Material cost increases shall be passed through to Customer upon Customer's approval.",
    "Material cost increases shall be passed through to Customer following approval by Customer.",
    "Material cost increases exceeding 5% shall be passed through to Customer.",
    "Savings, rather than material cost increases, shall be passed through to Customer.",
    "Material cost savings but not increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer less any savings retained by Manufacturer.",
    "Material cost savings shall be passed through to Customer and 50% of material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer and Customer approval is required.",
    "Savings from material cost reductions and price changes shall be passed through to Customer.",
    "Credits resulting from material cost increases or component price changes shall be passed through to Customer.",
    "Customer shall pay invoices less material cost savings passed through to Customer.",
    "Customer shall pay each invoice after material cost reductions are passed through to Customer.",
    "Customer shall pay invoices net of savings from material cost changes.",
    "Customer shall pay invoices reduced by component price changes in Customer's favor.",
    "Customer shall bear 50% of material cost increases.",
    "Customer shall pay invoices, and material cost savings shall be passed through to Customer.",
    "Customer shall reimburse Manufacturer for approved material cost increases only.",
    "Customer shall bear material cost increases; annual cap: EUR 10,000.",
    "Customer shall bear material cost increases; the annual cap is EUR 10,000.",
    "Customer shall bear material cost increases; the maximum per annum, regardless of volume, is ten thousand.",
    "Customer shall bear material cost increases; regardless of volume the maximum is ten thousand.",
    "Customer shall bear material cost increases; in any year the maximum is ten thousand.",
    "Customer shall bear material cost increases; the maximum per unit is ten.",
    "Customer shall bear material cost increases; the maximum for each quantity shipped is ten.",
    "Customer shall bear material cost increases; the volume-based maximum is ten thousand.",
    "Customer shall bear material cost increases; for storage and materials the maximum is ten thousand.",
    "Customer shall bear material cost increases; the inventory maximum is EUR 5,000.",
    "Customer shall bear material cost increases; Customer's exposure shall not exceed ten thousand per annum.",
    "Customer shall bear material cost increases; this shall not exceed 10% per annum.",
    "Customer shall bear material cost increases; storage capacity shall not exceed 500 pallets.",
    "Customer shall bear material cost increases, but only at a rate of 50%.",
    "Customer shall bear material cost increases; Customer's prior written approval is required.",
    "Material cost increases shall be passed through to Customer, but only in part.",
    "Material cost increases shall be passed through to Customer; such pass-through is at 50%.",
    "Material cost increases shall be passed through to Customer at one hundred basis points per quarter.",
    "Fifty (50) percent of material cost increases shall be passed through to Customer.",
    "Two-thirds of material cost increases shall be passed through to Customer.",
    "The first 5% of material cost increases shall be passed through to Customer.",
    "Material cost increases shall be shared equally and passed through to Customer.",
    "Material cost increases shall be passed through to Customer at a 0.5 ratio.",
    "Material cost increases shall be passed through to Customer when Customer agrees in writing.",
    "Material cost increases shall be passed through to Customer at Customer's discretion.",
    "Material cost increases agreed by Customer shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer after a 5% deductible.",
    "Material cost increases shall be passed through to Customer to the extent Customer agrees.",
    "Material cost increases shall be passed through to Customer provided Customer agrees.",
    "Material cost increases shall be passed through to Customer beyond a threshold of 5%.",
    "Savings on component costs and material cost increases avoided shall be passed through to Customer.",
    "Customer shall pay invoices with a credit for material cost increases avoided and savings passed through to Customer.",
    "Customer shall pay invoices after savings from material cost changes are passed through to Customer.",
    "Customer shall pay invoices, net of rebates arising from material cost increases and component price changes passed through to Customer.",
    "Customer shall pay invoices adjusted for material cost savings passed through to Customer.",
    "Manufacturer may adjust prices to reflect material cost savings.",
    "Customer shall pay invoices and Manufacturer shall ensure material cost savings are passed through to Customer.",
    # Labor is inside this topic: the playbook ask covers "component, material,
    # labor or freight costs", so labor left with Manufacturer is not full recovery.
    "Customer shall bear all component price increases and Manufacturer shall bear all labor.",
])
def test_incomplete_cost_recovery_is_review(sentence):
    _assert_single(_COST, sentence, _R)


# Cost: full recovery stays a commitment beside unrelated limits and savings.

@pytest.mark.parametrize("sentence", [
    "Customer shall bear documented material cost increases; Manufacturer shall maintain maximum storage capacity at 75% utilization.",
    "All material cost increases as well as savings shall be passed through to Customer.",
    "All material cost savings shall be passed through to Customer and all material cost increases shall be passed through to Customer.",
    "Customer shall bear material cost increases; Manufacturer shall maintain a maximum inventory level of 500 units.",
    "Customer shall bear material cost increases; the maximum order quantity is 10,000 units.",
    "Customer shall bear material cost increases; the maximum lead time is 12 weeks.",
    "100% of material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer at 100%.",
    "Material cost increases shall be passed through to Customer in full.",
    "All material cost increases shall be passed through to Customer upon written notice.",
    "All material cost increases shall be passed through to Customer at cost.",
    "Material cost increases together with savings shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer and savings shall be passed through to Customer.",
    "Rebates and material cost increases shall be passed through to Customer.",
    "Customer shall pay all material cost increases passed through to Customer.",
    "Customer shall pay material cost increases within thirty (30) days of invoice.",
    "Customer shall reimburse Manufacturer for all material cost increases.",
    "Customer shall pay all PPV on material costs.",
    "Customer shall pay any surcharge on raw materials.",
    "Customer shall bear material cost changes.",
    "Customer shall pay the price increases resulting from material cost changes.",
    "Customer shall bear material cost increases, and Manufacturer shall limit storage to a maximum capacity of 500 pallets.",
    "One hundred percent of material cost increases shall be passed through to Customer.",
    "One hundred percent (100%) of material cost increases shall be passed through to Customer.",
    "All component price increases and material cost savings shall be passed through to Customer.",
    "Manufacturer shall pass through to Customer all material cost increases and all material cost savings.",
    "All material cost increases, as well as all material cost decreases, shall be passed through to Customer.",
    "Material cost savings and material cost increases shall be passed through to Customer.",
    "Customer shall pay for all documented material cost increases on written notice.",
    "Customer shall reimburse Manufacturer for all PPV on material costs incurred.",
    "Manufacturer may increase component prices on written notice.",
    "Customer agrees that all material cost increases shall be passed through to Customer.",
    "Customer shall bear material cost increases; storage capacity has a maximum of 500 pallets.",
])
def test_full_cost_recovery_is_commitment(sentence):
    _assert_single(_COST, sentence, _C)


# Tariffs share the cap rule: a cap withholds the commitment.

@pytest.mark.parametrize("sentence", [
    "Customer shall bear all tariff increases; the maximum per annum is EUR 10,000.",
    "Customer shall bear all tariff increases; the annual maximum per contract year is ten thousand dollars.",
    "Customer shall bear all tariffs, and the maximum is 10,000 per year.",
    "Customer shall bear all tariffs; the annual cap is EUR 10,000.",
])
def test_capped_tariff_recovery_is_review(sentence):
    _assert_single(_TARIFF, sentence, _R)


# Tariffs: an unrelated operational limit does not.

@pytest.mark.parametrize("sentence", [
    "Customer shall bear all tariff increases; Manufacturer shall provide maximum storage capacity.",
    "Customer shall bear all tariff increases; Manufacturer shall maintain maximum storage capacity at 75% utilization.",
    "Customer shall bear all tariffs and duties.",
])
def test_unrelated_limit_keeps_tariff_commitment(sentence):
    _assert_single(_TARIFF, sentence, _C)


def test_net_of_savings_affects_cost_topic_but_not_payment_topic():
    sentence = ("Customer shall pay invoices within thirty (30) days of receipt net of material cost "
                "savings passed through to Customer.")
    _assert_single(_COST, sentence, _R)
    _assert_single(_PAY, sentence, _C)

# --- Step-3b review counterexamples and near neighbours -----------------------

# Cost: every route to a commitment needs full recovery. A fraction, deductible,
# Customer-set amount, alternative payer or eligible-quantity cap is review.

@pytest.mark.parametrize("sentence", [
    "Material cost increases shall be passed through to Customer at two fifths of actual increases.",
    "Material cost increases shall be passed through to Customer at three eighths of actual increases.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall absorb the first $10,000 of increases.",
    "Material cost increases shall be passed through to Customer; Customer will decide the amount.",
    "Manufacturer may adjust component prices to recover 50% of material cost increases.",
    "Manufacturer may adjust component prices to reflect material cost savings.",
    "Material cost increases shall be passed through to Customer or absorbed by Manufacturer.",
    "Customer shall bear material cost increases; maximum eligible quantity is 500 units.",
    "Material cost increases shall be passed through to Customer at one-tenth of actual increases.",
    "Four fifths of material cost increases shall be passed through to Customer.",
    "A fifth of material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer at 2/5 of actual increases.",
    "Material cost increases shall be passed through to Customer at 0.4 of actual increases.",
    "Material cost increases shall be passed through to Customer at the rate stated in Schedule B.",
    "Three quarters of material cost increases shall be passed through to Customer.",
    "Customer shall bear two fifths of material cost increases.",
    "Material cost increases in excess of $10,000 shall be passed through to Customer.",
    "Material cost increases exceeding ten thousand dollars shall be passed through to Customer.",
    "Customer shall bear $5,000 of material cost increases.",
    "Manufacturer shall absorb the first $10,000 of increases; all other material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer; the first $10,000 is absorbed by Manufacturer.",
    "Material cost increases shall be passed through to Customer; the first $10,000 of increases remains with Manufacturer.",
    "Material cost increases shall be passed through to Customer; a $10,000 deductible applies.",
    "Material cost increases shall be passed through to Customer, and Manufacturer shall pay the first EUR 10,000.",
    "Material cost increases shall be passed through to Customer; Customer's share is 40%.",
    "Material cost increases shall be passed through to Customer; Customer shall determine the amount.",
    "Material cost increases shall be passed through to Customer; the amount shall be determined by Customer.",
    "Material cost increases shall be passed through to Customer; Customer may reject any increase.",
    "Customer shall bear material cost increases; Manufacturer shall absorb the first $10,000 of increases.",
    "Manufacturer may adjust component prices on written notice; Manufacturer shall absorb the first $10,000 of increases.",
    "Manufacturer may adjust component prices to recover two fifths of material cost increases.",
    "Manufacturer may adjust component prices only with Customer's approval.",
    "Manufacturer may adjust component prices on written notice; Customer will decide the amount.",
    "Manufacturer may increase component prices to recover material cost increases or absorb them.",
    "Material cost increases shall be passed through to Customer, or absorbed by Manufacturer.",
    "Material cost increases shall be passed through to Customer or Manufacturer.",
    "Customer shall bear material cost increases or Manufacturer shall absorb them.",
    "Either Manufacturer or Customer shall bear material cost increases.",
    "Customer shall bear material cost increases; maximum quantity is 500 units.",
    "Customer shall bear material cost increases; the maximum covered volume is 500 units.",
    "Customer shall bear material cost increases; eligible quantity has a maximum of 500 units.",
    "Customer shall bear material cost increases; the maximum order quantity eligible for pass-through is 500 units.",
    "Manufacturer may adjust component prices on written notice; maximum eligible quantity is 500 units.",
    "Customer shall bear nine-tenths of all material cost increases.",
    "Customer shall bear a quarter of all material cost increases.",
    "Customer shall bear one quarter of all material cost increases.",
    "Customer shall bear two and one half percent of material cost increases.",
    "Customer shall bear most of the material cost increases.",
    "Manufacturer may increase component prices by 5% per year.",
    "Manufacturer may increase component prices by $2 per unit.",
    "Manufacturer may adjust component prices to recover part of material cost increases.",
    "Manufacturer may adjust component prices for material cost increases; the parties shall share such increases equally.",
    "Material cost increases shall be passed through to Customer; the parties shall share increases equally.",
    "Material cost increases shall be passed through to Customer; the amount will be negotiated by the parties.",
    "Material cost increases shall be passed through to Customer in an amount determined by Customer.",
    "Material cost increases shall be passed through to Customer; Manufacturer will cover ten percent of increases.",
    "Material cost increases shall be passed through to Customer; Supplier shall absorb the remainder.",
    "Material cost increases shall be passed through to Customer; Manufacturer absorbs the first ten thousand dollars.",
    "Material cost increases shall be passed through to Customer; the initial $10,000 shall be for Manufacturer's account.",
    "Material cost increases shall be passed through to Customer; the first $10,000 of increases is excluded.",
    "Material cost increases shall be passed through to Customer or, alternatively, absorbed by Manufacturer.",
    "Material cost increases shall be passed through to Customer or be absorbed by the Manufacturer.",
    "Material cost increases shall be passed through to Customer or shared by the parties.",
    "Material cost increases shall be absorbed by Manufacturer or passed through to Customer.",
    "Material cost increases shall be passed through to Customer and absorbed by Manufacturer in equal parts.",
    "Material cost increases shall be passed through to Customer; Manufacturer's deductible is $10,000.",
    "Material cost increases shall be passed through to Customer; Customer may choose the percentage it pays.",
    "Material cost increases shall be passed through to Customer; Customer must approve the increase.",
    "Customer shall bear material cost increases; the maximum recoverable quantity is 500 units.",
    "Customer shall bear material cost increases; the maximum number of units is 500.",
    "Customer shall bear material cost increases; the maximum annual volume is 500 units.",
    "Customer shall bear material cost increases; the cap applies to eligible units.",
    "Customer shall bear all material cost increases and Manufacturer shall absorb all labor.",
    "Material cost increases shall be passed through to Customer; increases shall be split equally between the parties.",
])
def test_recovery_not_shown_to_be_full_is_review(sentence):
    _assert_single(_COST, sentence, _R)


# Cost: full recovery stays a commitment beside unrelated duties and quantities.

@pytest.mark.parametrize("sentence", [
    "Material cost increases shall be passed through to Customer at 100% of actual increases.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall maintain storage at 75% utilization.",
    "Manufacturer may adjust component prices to recover all material cost increases on written notice.",
    "Material cost increases and decreases shall be passed through to Customer.",
    "Upward and downward material cost changes shall be passed through to Customer.",
    "Customer shall bear material cost increases; maximum storage capacity is 500 pallets.",
    "Manufacturer may adjust component prices every quarter on written notice.",
    "Manufacturer may adjust component prices to recover 100% of material cost increases.",
    "Manufacturer may adjust component prices to recover the full amount of material cost increases.",
    "Manufacturer may adjust component prices to reflect material cost increases and decreases.",
    "Manufacturer may adjust component prices on written notice; Manufacturer shall maintain storage at 75% utilization.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall retain records of material cost increases.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall absorb storage costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall retain material cost savings.",
    "Material cost increases shall be passed through to Customer; Customer will decide the delivery schedule.",
    "Material cost increases shall be passed through to Customer; Customer shall determine the amount of storage.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay a $500 storage fee.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall notify Customer of increases exceeding 5%.",
    "Material cost increases shall be passed through to Customer; title is retained by Manufacturer.",
    "Customer shall reimburse Manufacturer for all material cost increases borne by Manufacturer.",
    "Customer shall bear all material cost increases quoted by a third party supplier.",
    "Customer shall pay $50 per unit and all material cost increases.",
    "Customer shall bear material cost increases or surcharges.",
    "Material cost increases shall be passed through to Customer or its designee.",
    "Material cost increases shall be passed through to Customer at a rate of 100%.",
    "Customer shall bear material cost increases; maximum order quantity is 500 units.",
    "Customer shall bear material cost increases; maximum purchase order quantity is 500 units.",
    "Customer shall bear material cost increases; the maximum production volume is 500 units per week.",
    "Customer shall bear all material cost increases each quarter.",
    "Manufacturer may adjust component prices within thirty (30) days of written notice.",
    "Manufacturer may adjust component prices over the first 12 months of the term.",
    "Customer shall bear all material cost increases during the first two years.",
    "Customer shall bear all material cost increases above the quoted cost.",
    "Customer shall bear all material cost increases on or after 1/1/2027.",
    "Customer shall bear material cost increases; Manufacturer shall maintain warehouse humidity at 50%.",
    "Customer shall bear material cost increases; Manufacturer shall maintain a safety stock of 20% of orders.",
    "Customer shall bear material cost increases; Manufacturer shall ship two thirds of orders by air.",
    "Customer shall bear material cost increases; risk of loss is borne by Manufacturer.",
    "Customer shall bear material cost increases, and Customer shall approve engineering drawings.",
    "Customer shall bear material cost increases; Manufacturer shall pay taxes on its own income.",
    "Manufacturer may adjust component prices to pass through all material cost increases on written notice.",
    "Manufacturer may increase component prices effective the first day of each quarter.",
    "Customer shall bear all component price increases for part numbers in Schedule A.",
    "Material cost increases shall be passed through to Customer at a rate equal to 100% of the increase.",
    "Customer shall pay for 500 pounds of raw material and all material cost increases.",
    "Customer shall bear material cost increases; Manufacturer's maximum storage capacity is 500 pallets.",
    "Customer shall bear material cost increases; warehouse capacity has a maximum of 500 pallets.",
    "Manufacturer may adjust component prices at any time to reflect raw material cost increases.",
    "Customer shall reimburse Manufacturer for all material cost increases incurred by Manufacturer or its suppliers.",
    "Customer shall reimburse Manufacturer for all material cost increases paid by Manufacturer.",
    "Material cost increases shall be passed through to Customer; the parties shall share savings equally.",
    "Material cost increases shall be passed through to Customer; the parties shall share forecast data.",
])
def test_full_recovery_beside_unrelated_terms_is_commitment(sentence):
    _assert_single(_COST, sentence, _C)


# The cap rule is shared: an ambiguous quantity cap withholds every topic's
# commitment, and a named operational limit withholds none.

@pytest.mark.parametrize("topic_id,sentence,label", [
    (_TARIFF, "Customer shall bear all tariff increases; maximum eligible quantity is 500 units.", _R),
    (_TARIFF, "Customer shall bear all tariffs; the maximum quantity is 500 units.", _R),
    (_TARIFF, "Customer shall bear all tariffs capped at 5%.", _R),
    (_TARIFF, "Customer shall bear all tariff increases; maximum storage capacity is 500 pallets.", _C),
    (_TARIFF, "All tariff increases shall be passed through to Customer.", _C),
    (_PAY, "Payment terms are net 30; maximum eligible quantity is 500 units.", _R),
    (_PAY, "Payment terms are net 30; maximum storage capacity is 500 pallets.", _C),
])
def test_quantity_cap_rule_is_shared_by_topics(topic_id, sentence, label):
    _assert_single(topic_id, sentence, label)

# --- Step-3c review near variants ----------------------------------------------

# A production, delivery or shipping word does not make a labor or freight cost
# independent: the clause still leaves Manufacturer a cost the playbook ask covers.

@pytest.mark.parametrize("sentence,label", [
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all production labor costs.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all freight costs for delivery.", _R),
    ("Customer shall bear material cost increases; Manufacturer shall absorb all production labor costs.", _R),
    ("Manufacturer may adjust component prices on written notice; Manufacturer shall absorb all freight costs for delivery.", _R),
    ("Material cost increases shall be passed through to Customer; production labor costs shall be absorbed by Manufacturer.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb the cost of freight for each shipment.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all assembly labor.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all shipping costs.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all production costs.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb the remainder on delivery.", _R),
    ("Material cost increases shall be passed through to Customer; the parties shall share production labor costs equally.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb storage and freight costs.", _R),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all storage costs for inventory.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb all costs of storage.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb storage costs for raw materials.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall absorb tooling costs.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall pay 20% of storage fees.", _C),
    ("Material cost increases shall be passed through to Customer; storage costs shall be absorbed by Manufacturer.", _C),
    ("Material cost increases shall be passed through to Customer; the parties shall share warehouse costs equally.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall contribute 10% of production capacity.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall assume responsibility for delivery.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall retain production records.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall provide delivery notices.", _C),
])
def test_covered_cost_kept_beside_an_operation_word(sentence, label):
    _assert_single(_COST, sentence, label)


# Customer control of the surcharge or price is control of the recovery.

@pytest.mark.parametrize("sentence,label", [
    ("Material cost increases shall be passed through to Customer; Customer will determine the applicable surcharge.", _R),
    ("Material cost increases shall be passed through to Customer; Customer will determine the revised component prices.", _R),
    ("Customer shall bear material cost increases; Customer will determine the applicable surcharge.", _R),
    ("Manufacturer may adjust component prices on written notice; Customer will determine the revised component prices.", _R),
    ("Material cost increases shall be passed through to Customer; the applicable surcharge shall be determined by Customer.", _R),
    ("Material cost increases shall be passed through to Customer; Customer shall approve revised pricing.", _R),
    ("Material cost increases shall be passed through to Customer; Customer will determine the allowable cost.", _R),
    ("Material cost increases shall be passed through to Customer; Customer will determine the component prices for each production lot.", _R),
    ("Material cost increases shall be passed through to Customer; Customer will determine the storage location.", _C),
    ("Material cost increases shall be passed through to Customer; Customer shall approve tooling costs.", _C),
    ("Material cost increases shall be passed through to Customer; Customer will determine its resale prices.", _C),
    ("Material cost increases shall be passed through to Customer; Customer will set retail pricing.", _C),
    ("Material cost increases shall be passed through to Customer; Customer will determine the amount of each shipment.", _C),
    ("Material cost increases shall be passed through to Customer; Customer shall pay invoices by wire transfer.", _C),
])
def test_customer_sets_the_adjusted_price(sentence, label):
    _assert_single(_COST, sentence, label)


# "Savings from cost increases" is savings; the increase only describes it.

@pytest.mark.parametrize("sentence,label", [
    ("Manufacturer may adjust component prices to reflect savings from material cost increases.", _R),
    ("Manufacturer may adjust component prices to reflect savings realized by Manufacturer from material cost increases.", _R),
    ("Manufacturer may adjust component prices to reflect rebates on material cost increases.", _R),
    ("Manufacturer may adjust component prices to reflect reductions in material cost increases.", _R),
    ("Manufacturer may adjust component prices to reflect avoided material cost increases.", _R),
    ("Manufacturer may adjust component prices to reflect material cost savings and material cost increases.", _C),
    ("Manufacturer may adjust component prices to reflect savings and material cost increases.", _C),
    ("Manufacturer may adjust component prices to reflect savings as well as material cost increases.", _C),
    ("Manufacturer may adjust component prices to reflect increases and reductions in material costs.", _C),
    ("Manufacturer may adjust component prices to reflect reductions in and increases to material costs.", _C),
    ("Manufacturer may adjust component prices to pass on savings from redesign and to recover all material cost increases.", _C),
])
def test_price_adjustment_for_savings_only(sentence, label):
    _assert_single(_COST, sentence, label)


# A ratio is a share, whichever party carries each side of it.

@pytest.mark.parametrize("sentence,label", [
    ("Material cost increases shall be passed through to Customer on a 60:40 basis.", _R),
    ("Material cost increases shall be passed through to Customer on a 70 : 30 basis.", _R),
    ("Material cost increases shall be passed through to Customer at 50:50.", _R),
    ("Material cost increases shall be passed through to Customer on a 60-40 basis.", _R),
    ("Material cost increases shall be passed through to Customer on a sixty-forty basis.", _R),
    ("Material cost increases shall be passed through to Customer on a 3:1 basis.", _R),
    ("Customer shall bear material cost increases on a 60:40 basis.", _R),
    ("Manufacturer may adjust component prices for material cost increases on a 60:40 basis.", _R),
    ("Material cost increases shall be passed through to Customer; increases are allocated 60:40.", _R),
    ("Material cost increases shall be passed through to Customer on a 100% basis.", _C),
    ("Material cost increases shall be passed through to Customer on a 1:1 basis.", _C),
    ("Material cost increases shall be passed through to Customer on a one-to-one basis.", _C),
    ("Customer shall bear material cost increases notified by 10:30 on any business day.", _C),
    ("Customer shall bear material cost increases notified by 16:00 on any business day.", _C),
    ("Customer shall bear material cost increases for 60:40 solder.", _C),
    ("Material cost increases shall be passed through to Customer on a 60-90 day cycle.", _C),
    ("Material cost increases shall be passed through to Customer; Manufacturer shall maintain a 60:40 storage split.", _C),
])
def test_ratio_is_a_share(sentence, label):
    _assert_single(_COST, sentence, label)


# The increase may be waived instead of recovered.

@pytest.mark.parametrize("sentence,label", [
    ("Material cost increases shall be passed through to Customer or at Manufacturer's election waived.", _R),
    ("Material cost increases shall be passed through to Customer or, at Manufacturer's option, waived.", _R),
    ("Material cost increases shall be passed through to Customer, or at Manufacturer's election waived.", _R),
    ("Material cost increases shall be passed through to Customer or at the option of Manufacturer absorbed.", _R),
    ("Material cost increases shall be passed through to Customer at Manufacturer's election.", _C),
    ("Material cost increases shall be passed through to Customer or at Manufacturer's election to its designee.", _C),
])
def test_elective_waiver_is_an_alternative(sentence, label):
    _assert_single(_COST, sentence, label)


# A named metric clears only its own cap, not a second unexplained one.

@pytest.mark.parametrize("sentence,label", [
    ("Customer shall bear material cost increases; maximum storage capacity is 500 pallets and annual maximum is ten thousand.", _R),
    ("Customer shall bear material cost increases; maximum storage capacity is 500 pallets with an annual maximum of ten thousand.", _R),
    ("Customer shall bear material cost increases; annual maximum is ten thousand and maximum storage capacity is 500 pallets.", _R),
    ("Customer shall bear material cost increases; storage capacity has a maximum of 500 pallets and the annual maximum is ten thousand.", _R),
    ("Material cost increases shall be passed through to Customer; maximum storage capacity is 500 pallets and annual maximum is ten thousand.", _R),
    ("Customer shall bear material cost increases; maximum storage capacity is 500 pallets and maximum order quantity is 200 units.", _C),
    ("Customer shall bear material cost increases; maximum storage capacity is limited to 500 pallets.", _C),
    ("Customer shall bear material cost increases; storage capacity is limited to a maximum of 500 pallets.", _C),
    ("Customer shall bear material cost increases; maximum storage capacity is 500 pallets and is limited to 40 pallets per row.", _C),
    ("Customer shall bear material cost increases; maximum storage capacity, measured monthly, is limited to 500 pallets.", _C),
])
def test_each_cap_needs_its_own_metric(sentence, label):
    _assert_single(_COST, sentence, label)


@pytest.mark.parametrize("topic_id,sentence", [
    (_TARIFF, "Customer shall bear all tariffs"),
    (_PAY, "Payment terms are net 30"),
])
def test_second_unexplained_cap_is_shared_by_topics(topic_id, sentence):
    metric = "maximum storage capacity is 500 pallets"
    _assert_single(topic_id, f"{sentence}; {metric} and annual maximum is ten thousand.", _R)
    _assert_single(topic_id, f"{sentence}; {metric}.", _C)


# --- Labor and freight Manufacturer pays ---------------------------------------

# "Pay", "fund" and "reimburse" leave a labor or freight cost with Manufacturer
# as "absorb" does. Only a full reimbursement of the same cost clears it.

@pytest.mark.parametrize("sentence", [
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all labor costs.",
    "Customer shall bear material cost increases; Manufacturer shall pay all freight costs.",
    "Customer shall bear material cost increases; Manufacturer shall pay all labor costs.",
    "Manufacturer may adjust component prices on written notice; Manufacturer shall pay all freight costs.",
    "Manufacturer may adjust component prices on written notice; Manufacturer shall pay all labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall fund all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall fund all labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall reimburse all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall reimburse Customer for all labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall bear all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall cover all labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay for all freight.",
    "Material cost increases shall be passed through to Customer; Manufacturer pays all labor.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall promptly pay freight charges.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all production labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs for delivery.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay the cost of freight.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay 100% of labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay storage and freight costs.",
    "Material cost increases shall be passed through to Customer; all freight costs shall be paid by Manufacturer.",
    "Material cost increases shall be passed through to Customer; labor costs are funded by the Supplier.",
    "Material cost increases shall be passed through to Customer and freight costs shall be paid by Manufacturer.",
    "Material cost increases shall be passed through to Customer, and Manufacturer shall pay all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; Customer shall reimburse Manufacturer for storage costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight and labor costs; Customer shall reimburse Manufacturer for all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; Customer shall reimburse Manufacturer for inbound freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; Customer shall reimburse Manufacturer for half of such costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; Customer shall reimburse Manufacturer for freight cost increases.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all outbound freight costs; Customer shall pay all inbound freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; Customer may reimburse Manufacturer for such costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all labor costs and ship products at Customer's expense.",
])
def test_labor_or_freight_paid_by_manufacturer_is_review(sentence):
    _assert_single(_COST, sentence, _R)


@pytest.mark.parametrize("sentence", [
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay storage costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all costs of storage.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay storage costs for freight.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay tooling costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay inventory costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall fund tooling costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall reimburse storage costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall reimburse Customer for tooling costs.",
    "Material cost increases shall be passed through to Customer; storage costs shall be paid by Manufacturer.",
    "Material cost increases and freight costs shall be passed through to Customer and storage costs shall be paid by Manufacturer.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay labor union dues.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay freight cost savings to Customer.",
    "Material cost increases shall be passed through to Customer; Customer shall pay all freight costs.",
    "Material cost increases shall be passed through to Customer; all freight costs shall be paid by Customer.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs, and Customer shall reimburse Manufacturer in full.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all labor costs; Customer shall reimburse Manufacturer for such costs within thirty (30) days.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; such costs shall be reimbursed by Customer.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all labor costs reimbursed by Customer.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs at Customer's expense.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs and invoice Customer for such costs.",
    "Material cost increases shall be passed through to Customer; freight costs shall be paid by Manufacturer and reimbursed by Customer.",
    "Material cost increases shall be passed through to Customer; Customer shall reimburse Manufacturer for all amounts Manufacturer pays for freight.",
    "Customer shall reimburse Manufacturer for all material cost increases and all freight costs that are paid by Manufacturer.",
    "Customer shall bear all material cost increases and freight costs paid by Manufacturer.",
])
def test_independent_or_reimbursed_cost_stays_commitment(sentence):
    _assert_single(_COST, sentence, _C)


# --- Labels changed by the affirmative-eligibility oracle ------------------------
# These ten cases read "Customer commitment" before cra04-eligibility-1. Each is
# paired below with the nearest wording that does prove the recovery.

@pytest.mark.parametrize("sentence", [
    # Design 1(c), R03: a base cost with no stated extent is not full recovery.
    "Customer shall pay raw material costs passed through by Manufacturer.",
    # Design 1(d), R20: the recovery depends on a section or schedule not resolved.
    "As provided in Section 4, all material cost increases shall be passed through to Customer.",
    "Customer shall bear material cost increases as provided in Schedule A.",
    "Customer shall bear all material cost increases as provided in Section 4.2.",
    # R12/R13, C08: paying freight needs a repayment that refers back to it.
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay freight carriers on time.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay freight invoices when due.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs and Customer shall reimburse Manufacturer for all freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight and labor costs; Customer shall reimburse all documented freight and labor costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; all freight costs shall be passed through to Customer.",
])
def test_oracle_changed_commitment_to_review(sentence):
    _assert_single(_COST, sentence, _R)


@pytest.mark.parametrize("sentence", [
    "Customer shall pay all actual raw material costs passed through by Manufacturer.",
    "All material cost increases shall be passed through to Customer.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay all freight costs; "
    "Customer shall reimburse Manufacturer for those same freight costs.",
    "Material cost increases shall be passed through to Customer; Manufacturer shall pay freight invoices when due; "
    "Customer shall reimburse Manufacturer for such freight costs.",
])
def test_oracle_changed_commitment_pairs(sentence):
    _assert_single(_COST, sentence, _C)


def test_freight_only_price_right_is_not_a_component_commitment():
    # C02: only the freight increase is proved, so the topic stays open.
    sentence = ("Manufacturer may adjust component prices to reflect reductions in material costs "
                "and increases in freight costs.")
    _assert_topic(_COST, sentence, _PP_STATUS_NEEDS_REVIEW, {sentence: _C})
