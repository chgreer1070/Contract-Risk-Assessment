"""Independent CRA-04 regression: synthetic clauses and positive controls."""
import pytest

from generate_dashboard import (
    _PP_STATUS_COMMITMENT,
    _PP_STATUS_CONFLICTING,
    _PP_STATUS_NEEDS_REVIEW,
    build_contract_data,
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
