"""The write routes: validation of timesheets and expenses, draft invoices, deliveries.

Each test names the vendor behaviour it pins. Paths, methods and parameters are
the official RAML's (retrieved 2026-12-06); what the RAML does not say (the
business code of a refused transition, the status of a creation) is the mock's
assumption and is listed in docs/UNVERIFIED-FIELDS.md.
"""

from __future__ import annotations

import pytest

from tests.conftest import ADMIN, JWT

VALIDATOR = {"expectedValidator": "2"}


def _times_report(client, wanted: str) -> str:
    rows = client.get(
        "/api/times-reports", headers=JWT, params={"startMonth": "2026-01", "endMonth": "2026-12"}
    ).json()["data"]
    return next(r["id"] for r in rows if r["attributes"]["state"] == wanted)


def _expenses_report(client, wanted: str) -> str:
    rows = client.get("/api/expenses", headers=JWT, params={"maxResults": 500}).json()["data"]
    return next(
        r["attributes"]["expensesReport"]["id"]
        for r in rows
        if r["attributes"]["expensesReport"]["state"] == wanted
    )


def _journal(client) -> list[dict]:
    return client.get("/__admin/writes", headers=ADMIN).json()["writes"]


# ── Timesheets ────────────────────────────────────────────────────────────────


def test_validate_a_timesheet_moves_it_to_validated(client) -> None:
    report = _times_report(client, "waitingForValidation")
    response = client.post(f"/api/times-reports/{report}/validate", headers=JWT, params=VALIDATOR)
    assert response.status_code == 200
    assert response.json()["data"]["attributes"]["state"] == "validated"
    again = client.get(f"/api/times-reports/{report}", headers=JWT).json()
    assert again["data"]["attributes"]["state"] == "validated"
    assert _journal(client)[-1] | {"validator": "2"} == _journal(client)[-1]
    assert _journal(client)[-1]["from"] == "waitingForValidation"


def test_validating_twice_is_refused_and_writes_nothing(client) -> None:
    report = _times_report(client, "waitingForValidation")
    url = f"/api/times-reports/{report}/validate"
    assert client.post(url, headers=JWT, params=VALIDATOR).status_code == 200
    second = client.post(url, headers=JWT, params=VALIDATOR)
    assert second.status_code == 422
    assert "validated" in second.json()["errors"][0]["detail"]
    assert len(_journal(client)) == 1


def test_a_draft_timesheet_cannot_be_validated(client) -> None:
    report = _times_report(client, "savedAndNoValidation")
    response = client.post(f"/api/times-reports/{report}/validate", headers=JWT, params=VALIDATOR)
    assert response.status_code == 422
    assert _journal(client) == []


def test_expected_validator_is_required_and_must_exist(client) -> None:
    report = _times_report(client, "waitingForValidation")
    url = f"/api/times-reports/{report}/validate"
    missing = client.post(url, headers=JWT)
    assert missing.status_code == 422
    entry = missing.json()["errors"][0]
    assert entry["code"] == "1017"
    assert entry["source"] == {"parameter": "expectedValidator"}
    unknown = client.post(url, headers=JWT, params={"expectedValidator": "999999"})
    assert unknown.status_code == 422
    assert _journal(client) == []


def test_unvalidate_goes_back_to_waiting(client) -> None:
    report = _times_report(client, "validated")
    response = client.post(f"/api/times-reports/{report}/unvalidate", headers=JWT, params=VALIDATOR)
    assert response.status_code == 200
    assert response.json()["data"]["attributes"]["state"] == "waitingForValidation"


def test_reject_a_timesheet_needs_a_reason_and_a_known_type(client) -> None:
    report = _times_report(client, "waitingForValidation")
    url = f"/api/times-reports/{report}/reject"
    no_reason = client.post(url, headers=JWT, params=VALIDATOR)
    assert no_reason.status_code == 422
    assert no_reason.json()["errors"][0]["source"] == {"parameter": "reason"}
    bad_type = client.post(
        url, headers=JWT, params={**VALIDATOR, "reason": "x", "rejectTypeOf": "nope"}
    )
    assert bad_type.status_code == 422
    ok = client.post(url, headers=JWT, params={**VALIDATOR, "reason": "Missing day 12"})
    assert ok.status_code == 200
    assert ok.json()["data"]["attributes"]["state"] == "rejected"
    last = _journal(client)[-1]
    assert (last["reason"], last["rejectTypeOf"]) == (
        "Missing day 12",
        "correctionForPreviousValidator",
    )


def test_reject_accepts_the_body_form_of_the_raml(client) -> None:
    report = _times_report(client, "waitingForValidation")
    body = {
        "data": {
            "expectedValidator": 2,
            "reason": "Wrong project",
            "rejectTypeOf": "definitiveRefusal",
        }
    }
    response = client.post(f"/api/times-reports/{report}/reject", headers=JWT, json=body)
    assert response.status_code == 200
    assert _journal(client)[-1]["rejectTypeOf"] == "definitiveRefusal"


def test_unknown_timesheet_is_the_enveloped_404(client) -> None:
    response = client.post("/api/times-reports/999999/validate", headers=JWT, params=VALIDATOR)
    assert response.status_code == 404
    assert response.json()["errors"][0]["status"] == "404"


# ── Expenses reports ──────────────────────────────────────────────────────────


def test_the_expenses_report_is_served_with_its_state(client) -> None:
    report = _expenses_report(client, "waitingForValidation")
    body = client.get(f"/api/expenses-reports/{report}", headers=JWT).json()["data"]
    assert body["type"] == "expensesreport"
    assert body["attributes"]["state"] == "waitingForValidation"
    assert body["attributes"]["numberOfExpenses"] >= 1


def test_validating_a_report_changes_the_state_its_lines_carry(client) -> None:
    report = _expenses_report(client, "waitingForValidation")
    response = client.post(
        f"/api/expenses-reports/{report}/validate", headers=JWT, params=VALIDATOR
    )
    assert response.status_code == 200
    lines = client.get("/api/expenses", headers=JWT, params={"maxResults": 500}).json()["data"]
    states = {
        line["attributes"]["expensesReport"]["state"]
        for line in lines
        if line["attributes"]["expensesReport"]["id"] == report
    }
    assert states == {"validated"}


def test_reject_an_expenses_report_and_refuse_a_second_decision(client) -> None:
    report = _expenses_report(client, "waitingForValidation")
    params = {**VALIDATOR, "reason": "Receipt missing"}
    assert (
        client.post(
            f"/api/expenses-reports/{report}/reject", headers=JWT, params=params
        ).status_code
        == 200
    )
    again = client.post(f"/api/expenses-reports/{report}/validate", headers=JWT, params=VALIDATOR)
    assert again.status_code == 422
    assert [w["to"] for w in _journal(client)] == ["rejected"]


# ── Invoices ──────────────────────────────────────────────────────────────────


def _draft(order: str = "1", amount: float = 1000.0, quantity: float = 3) -> dict:
    return {
        "data": {
            "type": "invoice",
            "attributes": {
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "reference": "BOREAL-NOV",
                "invoiceRecords": [
                    {
                        "description": "Consulting",
                        "amountExcludingTax": amount,
                        "quantity": quantity,
                    }
                ],
            },
            "relationships": {"order": {"data": {"id": order, "type": "order"}}},
        }
    }


def test_create_an_invoice_makes_a_draft_with_server_totals(client) -> None:
    before = client.get("/api/orders/1", headers=JWT).json()["data"]["attributes"]
    response = client.post("/api/invoices", headers=JWT, params={"method": "legacy"}, json=_draft())
    assert response.status_code == 200
    invoice = response.json()["data"]
    assert invoice["attributes"]["state"] == 0
    assert invoice["attributes"]["turnoverInvoicedExcludingTax"] == 3000.0
    assert invoice["attributes"]["turnoverInvoicedIncludingTax"] == 3600.0
    assert invoice["relationships"]["order"]["data"]["id"] == "1"
    fetched = client.get(f"/api/invoices/{invoice['id']}", headers=JWT).json()["data"]
    assert fetched["attributes"]["reference"] == "BOREAL-NOV"
    after = client.get("/api/orders/1", headers=JWT).json()["data"]["attributes"]
    assert after["turnoverInvoicedExcludingTax"] == round(
        before["turnoverInvoicedExcludingTax"] + 3000.0, 2
    )


def test_a_draft_can_be_deleted_and_the_order_gets_its_figures_back(client) -> None:
    before = client.get("/api/orders/1", headers=JWT).json()["data"]["attributes"]
    created = client.post("/api/invoices", headers=JWT, json=_draft()).json()["data"]["id"]
    deleted = client.delete(f"/api/invoices/{created}", headers=JWT)
    assert deleted.status_code == 200
    assert client.get(f"/api/invoices/{created}", headers=JWT).status_code == 404
    after = client.get("/api/orders/1", headers=JWT).json()["data"]["attributes"]
    assert after == before


def test_a_sent_invoice_cannot_be_deleted(client) -> None:
    sent = next(
        i["id"]
        for i in client.get("/api/invoices", headers=JWT, params={"maxResults": 500}).json()["data"]
        if i["attributes"]["state"] == 1
    )
    response = client.delete(f"/api/invoices/{sent}", headers=JWT)
    assert response.status_code == 422
    assert client.get(f"/api/invoices/{sent}", headers=JWT).status_code == 200


def test_an_invoice_above_the_ordered_turnover_is_refused_with_4324(client) -> None:
    response = client.post(
        "/api/invoices", headers=JWT, json=_draft(amount=10_000_000.0, quantity=1)
    )
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "4324"
    assert _journal(client) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["data"]["relationships"].update(
            order={"data": {"id": "999999", "type": "order"}}
        ),
        lambda b: b["data"]["attributes"].update(invoiceRecords=[]),
        lambda b: b["data"]["attributes"]["invoiceRecords"][0].pop("amountExcludingTax"),
    ],
)
def test_a_malformed_invoice_is_refused(client, mutate) -> None:
    body = _draft()
    mutate(body)
    assert client.post("/api/invoices", headers=JWT, json=body).status_code == 422
    assert _journal(client) == []


# ── Deliveries ────────────────────────────────────────────────────────────────


def test_the_vendor_still_has_no_list_of_deliveries(client) -> None:
    assert client.get("/api/deliveries", headers=JWT).status_code == 405


def test_the_deliveries_fixture_lists_them_outside_the_contract(client) -> None:
    import boondmanager_mock as mock

    body = client.get("/__fixtures/deliveries", headers=JWT).json()
    assert body["meta"]["totals"]["rows"] == len(body["data"]) == 20
    assert {d["type"] for d in body["data"]} == {"delivery"}
    assert client.get("/__fixtures/deliveries").status_code == 401
    assert "/__fixtures/deliveries" not in mock.contract_openapi()["paths"]


# ── Shared behaviours: authentication, injected failures, reset ──────────────


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/api/times-reports/1/validate"),
        ("post", "/api/expenses-reports/1/reject"),
        ("post", "/api/invoices"),
        ("delete", "/api/invoices/1"),
    ],
)
def test_writes_need_authentication(client, method, path) -> None:
    assert getattr(client, method)(path).status_code == 401
    assert _journal(client) == []


def test_an_injected_failure_applies_to_a_write(client) -> None:
    report = _times_report(client, "waitingForValidation")
    rule = {"kind": "status", "scope": "/api/times-reports/*", "status": 503, "times": 1}
    assert client.post("/__admin/inject", headers=ADMIN, json=rule).status_code == 200
    url = f"/api/times-reports/{report}/validate"
    assert client.post(url, headers=JWT, params=VALIDATOR).status_code == 503
    assert _journal(client) == []
    assert client.post(url, headers=JWT, params=VALIDATOR).status_code == 200


def test_reset_forgets_the_writes(client) -> None:
    report = _times_report(client, "waitingForValidation")
    client.post(f"/api/times-reports/{report}/validate", headers=JWT, params=VALIDATOR)
    client.post("/__admin/reset", headers=ADMIN)
    assert _journal(client) == []
    assert _times_report(client, "waitingForValidation") == report
