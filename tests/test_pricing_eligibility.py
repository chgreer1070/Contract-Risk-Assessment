"""CRA-04 affirmative eligibility: a commitment needs positive proof (cra04-eligibility-1).

``pricing_eligibility_oracle.json`` was frozen from the design before the gate was
written. ``pricing_eligibility_variants.json`` holds wording tried against the gate
afterwards. All clauses are synthetic. Every check reads the dashboard output.
"""
import json
import re
from pathlib import Path

import pytest

import generate_dashboard as gd

HERE = Path(__file__).parent
ORACLE = json.loads((HERE / "pricing_eligibility_oracle.json").read_text("utf-8"))
VARIANTS = json.loads((HERE / "pricing_eligibility_variants.json").read_text("utf-8"))
COST, TARIFF, PAY = "component_cost_change", "tariffs_duties", "payment_timing"
C, STATED = gd._PP_LABEL_COMMITMENT, gd._PP_STATUS_COMMITMENT
P = "Customer shall reimburse Manufacturer for 100% of actual component, material, labor and freight cost increases"


def _pricing(text):
    return gd.build_contract_data(dict(
        contract_type="manufacturing", key_clauses_data=[], risk_assessment_data=[],
        recommended_actions="", contract_text=text))["pricingPayment"]


def _topic(topic_id, text):
    return next(t for t in _pricing(text)["topics"] if t["id"] == topic_id)


def _panel(topic):
    return gd.format_pricing_payment_panel({"topics": [topic]})


def _assert_committed(topic):
    assert topic["status"] == STATED
    assert "proposedAsk" not in topic
    assert C in [q["label"] for q in topic["quotes"]]
    assert gd._PP_PROPOSED_ASK_LABEL not in _panel(topic)


def _assert_withheld(topic):
    """No commitment anywhere in the output, and the ask is offered."""
    assert topic["status"] != STATED
    assert C not in [q["label"] for q in topic["quotes"]]
    assert topic["proposedAsk"]
    panel = _panel(topic)
    assert "Customer commitment" not in panel
    assert gd._PP_PROPOSED_ASK_LABEL in panel
    for record in topic["eligibility"]:
        assert record["disposition"] == "needs review"
        assert record["reasons"]
        assert set(record["reasons"]) <= set(gd._PP_REASONS)
    if topic["eligibility"]:
        assert "Why review: " in panel


@pytest.mark.parametrize("case", ORACLE, ids=[c["id"] for c in ORACLE])
def test_frozen_oracle(case):
    topic = _topic(case["topic"], case["text"])
    if case["expect"] == "C":
        _assert_committed(topic)
        proved = [r for r in topic["eligibility"] if r["disposition"] == "commitment"]
        if case["scope"]:
            assert {name for r in proved for name in r["scope"]} == set(case["scope"])
    elif case["expect"] == "C-partial":
        # A narrower commitment is shown, and the topic itself stays open.
        assert topic["status"] == gd._PP_STATUS_NEEDS_REVIEW
        assert [q["label"] for q in topic["quotes"]] == [C]
        assert topic["eligibility"][0]["scope"] == case["scope"]
        assert topic["proposedAsk"]
        assert "component and material costs are not covered" in _panel(topic)
    elif case["expect"] == "E":
        assert topic["status"] == gd._PP_STATUS_EXPOSURE
        assert topic["proposedAsk"]
    else:
        assert case["expect"] == "R"
        _assert_withheld(topic)


@pytest.mark.parametrize("case", VARIANTS, ids=[c["id"] for c in VARIANTS])
def test_variant_wording(case):
    topic = _topic(case["topic"], case["text"])
    if case["expect"] == "C":
        _assert_committed(topic)
    else:
        _assert_withheld(topic) if topic["quotes"] else None
        assert topic["status"] != STATED


# R12 and R13: whatever verb leaves Manufacturer the cost, in any order or join.

VERBS = [
    "incur all {k} costs", "finance all {k} costs", "meet all {k} costs", "settle all {k} costs",
    "discharge all {k} costs", "retain responsibility for all {k} costs", "contribute toward {k} costs",
    "credit Customer for all {k} costs", "be liable for all {k} costs", "be charged for all {k} costs",
    "be required to pay all {k} costs", "bear all {k} costs", "absorb all {k} costs", "pay all {k} costs",
]
JOINS = ["{a}. {b}.", "{b}. {a}.", "{a}; {b}.", "{b}; {a}.", "{a}, and {b}.", "{a} and {b}.",
         "{a}.\n\n{b}."]
FINAL = ("bear", "absorb", "credit")
RECOVERY = {"freight": "All actual freight costs shall be passed through in full to Customer",
            "labor": "Customer shall reimburse Manufacturer in full for actual labor costs"}


@pytest.mark.parametrize("join", JOINS)
@pytest.mark.parametrize("kind", ["freight", "labor", "material", "component", "shipping"])
@pytest.mark.parametrize("verb", VERBS)
def test_manufacturer_burden_blocks_the_commitment(verb, kind, join):
    burden = "Manufacturer shall " + verb.format(k=kind)
    for recovery in filter(None, (P, RECOVERY.get(kind))):
        _assert_withheld(_topic(COST, join.format(a=recovery, b=burden)))


@pytest.mark.parametrize("join", JOINS)
@pytest.mark.parametrize("kind", ["storage", "tooling", "inventory"])
@pytest.mark.parametrize("verb", VERBS)
def test_disjoint_burden_keeps_the_commitment(verb, kind, join):
    _assert_committed(_topic(COST, join.format(a=P, b="Manufacturer shall " + verb.format(k=kind))))


@pytest.mark.parametrize("join", ["{a}. {b}. {c}.", "{b}. {c}. {a}.", "{a}; {b}; {c}."])
@pytest.mark.parametrize("verb", VERBS)
def test_only_a_linked_repayment_bridges_an_advance(verb, join):
    burden = "Manufacturer shall " + verb.format(k="freight")
    linked = "Customer shall reimburse Manufacturer for 100% of those same actual freight costs"
    topic = _topic(COST, join.format(a=P, b=burden, c=linked))
    # "Bear", "absorb" and "credit" say who ends up with the cost, not who advances it.
    if verb.startswith(FINAL):
        _assert_withheld(topic)
    else:
        _assert_committed(topic)
    for other in ("Customer shall reimburse Manufacturer for all actual freight costs",
                  "Customer shall reimburse Manufacturer for 50% of those same freight costs",
                  "Customer may reimburse Manufacturer for those same freight costs",
                  "Customer shall reimburse Manufacturer for those same labor costs"):
        _assert_withheld(_topic(COST, join.format(a=P, b=burden, c=other)))


# Minimal pairs: one changed term flips the result, whatever the case or spacing.

@pytest.mark.parametrize("topic_id,good,bad", [
    (COST, P + ".", P.replace("100%", "50%") + "."),
    (COST, P + ".", P.replace("shall", "may") + "."),
    (COST, P + ".", "Manufacturer shall reimburse Customer" + P.split("Manufacturer", 1)[1] + "."),
    (COST, P + ".", P.replace("increases", "savings") + "."),
    (COST, P + ". Manufacturer shall pay all storage costs.", P + ". Manufacturer shall pay all costs."),
    (TARIFF, "All tariff increases shall be passed through to Customer.",
     "All tariff savings shall be passed through to Customer."),
    (TARIFF, "Customer shall bear 100% of tariffs.", "Customer shall bear 50% of tariffs."),
    (PAY, "Customer shall pay invoices within thirty (30) days of receipt of the invoice.",
     "Customer shall pay invoices within thirty (30) days of receipt of payment from its customer."),
])
def test_minimal_pairs(topic_id, good, bad):
    for change in (str, str.upper, lambda t: t.replace(" ", "  "), lambda t: t.replace(" ", "\n"),
                   lambda t: t.replace("Customer", "Buyer").replace("Manufacturer", "Supplier")
                   if "Customer shall" not in t or topic_id == COST else t):
        assert _topic(topic_id, change(good))["status"] == STATED, change(good)
        assert _topic(topic_id, change(bad))["status"] != STATED, change(bad)


@pytest.mark.parametrize("topic_id,text,reason", [
    (TARIFF, "All tariff savings shall be passed through to Customer.", "SAVINGS_ONLY"),
    (TARIFF, "Customer shall bear 50% of tariffs.", "EXTENT_PARTIAL"),
    (PAY, "Payment is due net 30, provided Customer has received payment from its end customer.", "CONTINGENT"),
    (PAY, "Manufacturer shall pay Customer within thirty (30) days of receipt.", "WRONG_DIRECTION"),
    (COST, "Customer shall bear material cost increases as provided in Schedule A.", "UNRESOLVED_REFERENCE"),
    (COST, "Material costs are passed through to Customer.", "EXTENT_UNKNOWN"),
    (COST, P + "; Manufacturer shall incur all freight costs.", "COMPETING_ALLOCATION"),
])
def test_review_reason_is_specific(topic_id, text, reason):
    assert _topic(topic_id, text)["eligibility"][0]["reasons"] == [reason]


def test_topics_are_proved_separately():
    text = P + ". Payment terms are net 30, provided Customer is paid by its customer."
    _assert_committed(_topic(COST, text))
    _assert_withheld(_topic(PAY, text))
    text = P + ". Customer shall bear 50% of tariffs."
    _assert_committed(_topic(COST, text))
    _assert_withheld(_topic(TARIFF, text))


def test_competing_sentence_is_quoted_with_its_reason_and_section():
    other = "Manufacturer shall pay all freight costs."
    topic = next(t for t in gd.build_contract_data(dict(
        contract_type="manufacturing", risk_assessment_data=[], recommended_actions="",
        key_clauses_data=[
            {"clauseType": "Price", "section": "Section 5", "extractedClause": P + ".", "summary": "a"},
            {"clauseType": "Freight", "section": "Section 9", "extractedClause": other, "summary": "b"},
        ]))["pricingPayment"]["topics"] if t["id"] == COST)
    assert topic["quotes"] == [
        {"text": P + ".", "label": gd._PP_LABEL_NEEDS_REVIEW, "section": "Section 5"},
        {"text": other, "label": gd._PP_LABEL_NEEDS_REVIEW, "section": "Section 9"},
    ]
    first = topic["eligibility"][0]
    assert first["reasons"] == ["COMPETING_ALLOCATION"]
    assert first["conflictsWith"] == [other]
    assert first["scope"] == ["component", "material", "labor", "freight"]
    assert "Manufacturer also carries a cost in the same scope" in _panel(topic)


def test_manufacturer_burden_keeps_the_conflicting_status():
    topic = _topic(COST, P + ". Manufacturer shall bear all material costs.")
    assert topic["status"] == gd._PP_STATUS_CONFLICTING
    _assert_withheld(topic)


def test_panel_states_scope_and_unstated_extent():
    stated = _panel(_topic(COST, "All material cost increases shall be passed through to Customer."))
    unstated = _panel(_topic(COST, "Material cost increases shall be passed through to Customer."))
    assert "Commitment covers only: material (increases)." in stated
    assert "does not say" not in stated
    assert "The wording does not say “all” or “100%”." in unstated


def test_unstated_extent_policy_can_be_made_strict(monkeypatch):
    monkeypatch.setattr(gd, "_PP_ACCEPT_UNSTATED_EXTENT", False)
    for text in ("Material cost increases shall be passed through to Customer.",
                 "Manufacturer may adjust component prices on written notice."):
        _assert_withheld(_topic(COST, text))
    _assert_committed(_topic(COST, P + "."))


@pytest.mark.parametrize("topic_id,promise", [
    (COST, P + "."), (TARIFF, "Customer shall bear all tariffs."), (PAY, "Payment terms are net 30."),
])
def test_next_sentence_that_refers_back_is_review(topic_id, promise):
    for later in ("Such obligation lapses after the first year.", "This promise is non-binding.",
                  "The foregoing is aspirational."):
        _assert_withheld(_topic(topic_id, f"{promise} {later}"))
        # Away from the promise, or about the agreement, it is a different subject.
        _assert_committed(_topic(topic_id, f"{later} {promise}"))
    _assert_committed(_topic(topic_id, f"{promise} This Agreement is governed by Texas law."))


def test_unknown_word_anywhere_in_the_recovery_is_review():
    words = P.split()
    for position in range(1, len(words) + 1):
        text = " ".join([*words[:position], "zorbed", *words[position:]]) + "."
        assert _topic(COST, text)["status"] != STATED, text


def test_rule_version_is_recorded_and_page_carries_the_note():
    pricing = _pricing(P + ".")
    assert pricing["eligibilityRule"] == "cra04-eligibility-1"
    page = gd.generate_dashboard_html(dict(
        contract_type="manufacturing", key_clauses_data=[], risk_assessment_data=[],
        recommended_actions="", contract_text=P + "."))
    assert "Commitment covers only: component, material, labor and freight (increases)." in page
    assert re.search(r'"eligibilityRule":\s*"cra04-eligibility-1"', page)
