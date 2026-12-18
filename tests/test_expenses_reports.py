"""Expenses reports a connector writes lines into: create, set the lines, list, types.

From the public OpenAPI (read 2026-12-18), NOT observed on a tenant: one report
per person and month (422, code 3804), a new report is `savedAndNoValidation`,
lines are the report's `actualExpenses` and a `PUT` sets them. That the PUT
REPLACES the array (a line it is not sent is deleted), that a submitted report
refuses it, and how a title or `tax` is read are the mock's assumptions
(docs/UNVERIFIED-FIELDS.md).
"""

from __future__ import annotations

from typing import Any

from tests.conftest import ADMIN, JWT

PERSON = "7"  # Nantes agency; reports for 2026-05, -06 (validated) and -07 (waiting)


def _create(client, person: str = PERSON, term: str = "2026-08"):
    body = {
        "data": {
            "type": "expensesreport",
            "attributes": {"term": term},
            "relationships": {"resource": {"data": {"id": person, "type": "resource"}}},
        }
    }
    return client.post("/api/expenses-reports", headers=JWT, json=body)


def _line(title: str, **more: Any) -> dict[str, Any]:
    return {
        "startDate": "2026-08-04",
        "number": 1,
        "title": title,
        "amountIncludingTax": 18.4,
        "tax": 3.07,
        "reinvoiced": False,
        "isKilometricExpense": False,
        "activityType": "internal",
        "expenseType": {"reference": 4},
        "delivery": {"data": None},
        "batch": {"data": None},
        "project": {"data": None},
        **more,
    }


def _put(client, report: str, lines: list[dict[str, Any]]):
    body = {"data": {"type": "expensesreport", "attributes": {"actualExpenses": lines}}}
    return client.put(f"/api/expenses-reports/{report}", headers=JWT, json=body)


def test_a_new_report_is_an_empty_draft_of_the_person_s_agency(client) -> None:
    response = _create(client)
    assert response.status_code == 200, response.text
    report = response.json()["data"]
    assert report["attributes"]["term"] == "2026-08"
    assert report["attributes"]["state"] == "savedAndNoValidation"
    assert report["attributes"]["actualExpenses"] == [] and report["attributes"]["closed"] is False
    assert report["relationships"]["resource"]["data"]["id"] == PERSON
    assert report["relationships"]["agency"]["data"]["id"] == "3"
    again = client.get(f"/api/expenses-reports/{report['id']}", headers=JWT).json()["data"]
    assert again["attributes"]["state"] == "savedAndNoValidation"


def test_one_report_per_person_and_month(client) -> None:
    assert _create(client).status_code == 200
    second = _create(client)
    assert second.status_code == 422
    assert second.json()["errors"][0]["code"] == "3804"
    existing = _create(client, term="2026-07")  # a month the dataset already has
    assert existing.status_code == 422 and existing.json()["errors"][0]["code"] == "3804"


def test_a_malformed_creation_is_refused(client) -> None:
    assert _create(client, term="2026-13").status_code == 422
    assert _create(client, person="999").status_code == 422


def test_the_lines_put_are_the_lines_read_and_appear_in_expenses(client) -> None:
    report = _create(client).json()["data"]["id"]
    response = _put(client, report, [_line("[source:tx-1] Toll"), _line("Parking", number=2)])
    assert response.status_code == 200, response.text
    lines = response.json()["data"]["attributes"]["actualExpenses"]
    assert [(x["number"], x["title"]) for x in lines] == [(1, "[source:tx-1] Toll"), (2, "Parking")]
    assert lines[0]["expenseType"] == {"reference": 4, "taxRate": 20.0, "name": "Toll & fuel"}
    assert lines[0]["project"] == {"data": None} and lines[0]["tax"] == 3.07
    rows = client.get("/api/expenses", headers=JWT, params={"maxResults": 500}).json()["data"]
    mine = [r for r in rows if r["attributes"]["expensesReport"]["id"] == report]
    assert {r["id"] for r in mine} == {x["id"] for x in lines}
    writes = client.get("/__admin/writes", headers=ADMIN).json()["writes"]
    assert [w["action"] for w in writes] == ["create_expenses_report", "update_expenses_report"]


def test_a_put_replaces_the_array_a_line_not_sent_is_deleted(client) -> None:
    report = _create(client).json()["data"]["id"]
    first = _put(client, report, [_line("Kept"), _line("Dropped", number=2)])
    kept, dropped = first.json()["data"]["attributes"]["actualExpenses"]
    echoed = {**_line("Kept, renamed"), "id": kept["id"]}
    second = _put(client, report, [echoed, _line("New", number=3)])
    lines = second.json()["data"]["attributes"]["actualExpenses"]
    assert [(x["id"] == kept["id"], x["title"]) for x in lines] == [
        (True, "Kept, renamed"),
        (False, "New"),
    ]
    rows = client.get("/api/expenses", headers=JWT, params={"maxResults": 500}).json()["data"]
    assert dropped["id"] not in {r["id"] for r in rows}
    assert client.get("/__admin/writes", headers=ADMIN).json()["writes"][-1]["dropped"] == [
        dropped["id"]
    ]


def test_a_report_no_longer_a_draft_refuses_a_put(client) -> None:
    rows = client.get(f"/api/resources/{PERSON}/expenses-reports", headers=JWT).json()["data"]
    waiting = next(r["id"] for r in rows if r["attributes"]["state"] == "waitingForValidation")
    response = _put(client, waiting, [_line("Late")])
    assert (
        response.status_code == 422
        and "waitingForValidation" in response.json()["errors"][0]["detail"]
    )


def test_a_put_the_openapi_refuses_changes_nothing(client) -> None:
    report = _create(client).json()["data"]["id"]
    assert _put(client, report, [_line("A")]).status_code == 200
    for bad in (
        [_line("B", file="receipt.pdf")],  # not in the PUT item schema
        [{k: v for k, v in _line("B").items() if k != "activityType"}],
        [_line("B", expenseType={"reference": 7})],  # no longer in use
        [_line("B", expenseType={"reference": 99})],
        [_line("B", startDate="04/08/2026")],
        [_line("B", id="1")],  # a line of another report
        [_line("B", activityType="holiday")],
    ):
        response = _put(client, report, bad)
        assert response.status_code == 422, (bad, response.text)
    lines = client.get(f"/api/expenses-reports/{report}", headers=JWT).json()["data"]["attributes"]
    assert [x["title"] for x in lines["actualExpenses"]] == ["A"]


def test_a_person_s_reports_newest_month_first(client) -> None:
    created = _create(client).json()["data"]["id"]
    response = client.get(f"/api/resources/{PERSON}/expenses-reports", headers=JWT)
    assert response.status_code == 200
    rows = response.json()["data"]
    assert [r["attributes"]["term"] for r in rows] == ["2026-08", "2026-07", "2026-06", "2026-05"]
    assert rows[0]["id"] == created and response.json()["meta"]["totals"]["rows"] == 4
    assert "actualExpenses" not in rows[0]["attributes"]
    assert client.get("/api/resources/999/expenses-reports", headers=JWT).status_code == 404


def test_an_agency_s_expense_types(client) -> None:
    response = client.get("/api/agencies/3/activity-expenses", headers=JWT)
    assert response.status_code == 200
    types = response.json()["data"]["attributes"]["expenseTypes"]
    assert {t["reference"]: (t["name"], t["taxRate"], t["state"]) for t in types}[4] == (
        "Toll & fuel",
        20.0,
        True,
    )
    assert [t["reference"] for t in types if not t["state"]] == [7]
    assert client.get("/api/agencies/999/activity-expenses", headers=JWT).status_code == 404


def test_the_routes_need_the_token(client) -> None:
    assert client.post("/api/expenses-reports", json={}).status_code == 401
    assert client.get("/api/agencies/3/activity-expenses").status_code == 401
