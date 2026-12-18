"""Narrowing a list without walking it — what a production tenant was measured doing (2026-12-18).

docs/comparisons/2026-12-18.md holds the measure;
`scripts/probe_filters.py --target mock` replays it here.
"""

from __future__ import annotations

from typing import Any

from conftest import JWT
from fastapi.testclient import TestClient


def _list(client: TestClient, path: str, **params: Any) -> dict[str, Any]:
    response = client.get(f"/api/{path}", headers=JWT, params={"maxResults": 500, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _total(client: TestClient, path: str, **params: Any) -> int:
    return _list(client, path, **params)["meta"]["totals"]["rows"]


def _rel(item: dict[str, Any], name: str) -> str | None:
    data = ((item.get("relationships") or {}).get(name) or {}).get("data") or {}
    return data.get("id")


def _chain(client: TestClient) -> tuple[str, str, str, str]:
    """An invoice, its order, the order's project and the project's company."""
    invoice = next(i for i in _list(client, "invoices")["data"] if _rel(i, "order"))
    order = _rel(invoice, "order")
    project = _rel(client.get(f"/api/orders/{order}", headers=JWT).json()["data"], "project")
    company = _rel(client.get(f"/api/projects/{project}", headers=JWT).json()["data"], "company")
    assert order and project and company
    return invoice["id"], order, project, company


def test_an_id_parameter_is_ignored_and_answers_the_whole_table(client):
    _, order, project, company = _chain(client)
    everything = _total(client, "invoices")
    assert _total(client, "invoices", companyId=company) == everything
    assert _total(client, "invoices", orderId=order) == everything
    assert _total(client, "orders", projectId=project) == _total(client, "orders")


def test_references_select_the_linked_rows(client):
    invoice, order, project, company = _chain(client)
    by_order = _list(client, "invoices", keywords=f"BDC{order}")["data"]
    assert by_order and all(_rel(i, "order") == order for i in by_order)
    assert [i["id"] for i in _list(client, "invoices", keywords=f"FACT{invoice}")["data"]] == [
        invoice
    ]

    # An invoice belongs to its order's project and to that project's company.
    orders_of_project = {o["id"] for o in _list(client, "orders", keywords=f"PRJ{project}")["data"]}
    assert order in orders_of_project
    by_project = _list(client, "invoices", keywords=f"PRJ{project}")["data"]
    assert {_rel(i, "order") for i in by_project} <= orders_of_project
    by_company = _total(client, "invoices", keywords=f"CSOC{company}")
    assert len(by_order) <= len(by_project) <= by_company < _total(client, "invoices")

    projects = _list(client, "projects", keywords=f"CSOC{company}")["data"]
    assert projects and all(_rel(p, "company") == company for p in projects)


def test_references_are_anded_and_a_missing_record_answers_nothing(client):
    _, order, project, company = _chain(client)
    both = _total(client, "invoices", keywords=f"CSOC{company} PRJ{project}")
    assert both == _total(client, "invoices", keywords=f"PRJ{project}")
    assert _total(client, "invoices", keywords="BDC999999999") == 0
    assert _total(client, "invoices", keywords=f"BDC{order} PRJ999999999") == 0


def test_states_filter_and_an_undeclared_code_is_ignored(client):
    everything = _total(client, "invoices")
    by_state = {n: _list(client, "invoices", **{"states[]": n})["data"] for n in (0, 1, 2, 3)}
    for n, rows in by_state.items():
        assert rows, f"the dataset renders invoices in state {n}"
        assert all(r["attributes"]["state"] == n for r in rows)
    assert sum(len(rows) for rows in by_state.values()) == everything
    assert _total(client, "invoices", states=3) == len(by_state[3])  # the plain form too
    # Several codes: their union.
    union = client.get(
        "/api/invoices",
        headers=JWT,
        params=[("states[]", "0"), ("states[]", "3"), ("maxResults", "500")],
    ).json()
    assert union["meta"]["totals"]["rows"] == len(by_state[0]) + len(by_state[3])

    # Orders know 0 (archived) and 1 (current); 2 is not declared, so the filter is ignored.
    orders = _total(client, "orders")
    archived, current = (
        _total(client, "orders", **{"states[]": 0}),
        _total(client, "orders", **{"states[]": 1}),
    )
    assert archived and current and archived + current == orders
    assert _total(client, "orders", **{"states[]": 2}) == orders


def test_a_reference_combines_with_states(client):
    _, order, _, _ = _chain(client)
    rows = _list(client, "invoices", keywords=f"BDC{order}", **{"states[]": 3})["data"]
    assert all(_rel(r, "order") == order and r["attributes"]["state"] == 3 for r in rows)


def test_the_dictionary_declares_the_measured_codes(client):
    setting = client.get("/api/application/dictionary", headers=JWT).json()["data"]["setting"]
    assert [e["id"] for e in setting["state"]["invoice"]] == [0, 1, 2, 3]
    assert [e["id"] for e in setting["state"]["order"]] == [0, 1]
