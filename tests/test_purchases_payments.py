"""Purchases and their payments, writable; documents attached to them (0.15.0).

What a real tenant shows (read-only, values anonymised): a company card's
monthly spending is ONE purchase a year, `typeOf` 41, `subscription` 1, and at
creation ONE payment per month, `state` 3, at the forecast amounts. The payment
detail's field names were read there too. Every validation, status and the
whole `/documents` surface are the mock's assumptions
(docs/UNVERIFIED-FIELDS.md, section 9).
"""

from __future__ import annotations

from typing import Any

from tests.conftest import ADMIN, JWT

TITLE = "CB BOREAL XY 2026"
AGENCY = "1"
MANAGER = "2"


def _supplier(client) -> str:
    return str(client.get("/api/companies", headers=JWT).json()["data"][0]["id"])


def _card_purchase(client, **attributes: Any):
    body = {
        "data": {
            "type": "purchase",
            "attributes": {
                "title": TITLE,
                "typeOf": 41,
                "subscription": 1,
                "state": 1,
                "date": "2026-01-01",
                "startDate": "2026-01-01",
                "endDate": "2026-12-31",
                "amountExcludingTax": 2000,
                "taxRate": 20,
                "paymentMethod": 3,
                **attributes,
            },
            "relationships": {
                "company": {"data": {"id": _supplier(client), "type": "company"}},
                "mainManager": {"data": {"id": MANAGER, "type": "resource"}},
                "agency": {"data": {"id": AGENCY, "type": "agency"}},
            },
        }
    }
    return client.post("/api/purchases", headers=JWT, json=body)


def _tab(client, purchase: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/purchases/{purchase}/payments", headers=JWT)
    assert response.status_code == 200, response.text
    return response.json()["data"]  # type: ignore[no-any-return]


def _journal(client) -> list[dict[str, Any]]:
    return client.get("/__admin/writes", headers=ADMIN).json()["writes"]  # type: ignore[no-any-return]


def _upload(client, parent_type: str, parent_id: str, **files: Any):
    return client.post(
        "/api/documents",
        headers=JWT,
        data={"parentType": parent_type, "parentId": parent_id},
        files=files or {"file": ("receipt-2026-03.pdf", b"%PDF-1.4 receipt", "application/pdf")},
    )


# ── Creating a purchase ──────────────────────────────────────────────────────


def test_a_monthly_purchase_generates_one_scheduled_payment_per_month(client) -> None:
    before = client.get("/api/payments", headers=JWT).json()["meta"]["totals"]["rows"]
    response = _card_purchase(client)
    assert response.status_code == 200, response.text
    purchase = response.json()["data"]
    attrs = purchase["attributes"]
    assert attrs["reference"].startswith("ACH-") and attrs["reference"].endswith(
        f"-{int(purchase['id']):03d}"
    )
    assert (attrs["typeOf"], attrs["subscription"], attrs["state"]) == (41, 1, 1)
    assert attrs["quantity"] == 12 and attrs["totalAmountExcludingTax"] == 24000
    assert purchase["relationships"]["agency"]["data"] == {"id": AGENCY, "type": "agency"}
    assert purchase["relationships"]["contact"] == {"data": None}

    rows = _tab(client, purchase["id"])
    assert len(rows) == 12
    assert [r["attributes"]["startDate"] for r in rows] == [
        f"2026-{m:02d}-01" for m in range(1, 13)
    ]
    assert rows[1]["attributes"]["endDate"] == "2026-02-28"
    for row in rows:
        a = row["attributes"]
        assert a["state"] == 3 and a["number"] == "" and a["numberOfFiles"] == 0
        assert (a["amountExcludingTax"], a["amountIncludingTax"]) == (2000, 2400)
        assert a["date"] == a["expectedDate"] == a["startDate"]
        assert "informationComments" not in a and "relationships" not in row

    detail = client.get(f"/api/payments/{rows[0]['id']}", headers=JWT).json()["data"]
    assert detail["attributes"]["paymentMethod"] == 3
    assert detail["attributes"]["taxRates"] == [20]
    assert detail["relationships"]["purchase"]["data"]["id"] == purchase["id"]
    assert detail["relationships"]["files"] == {"data": []}
    after = client.get("/api/payments", headers=JWT).json()["meta"]["totals"]["rows"]
    assert after == before + 12
    assert _journal(client)[-1]["action"] == "create_purchase"
    assert len(_journal(client)[-1]["payments"]) == 12


def test_a_created_purchase_is_found_by_its_title(client) -> None:
    created = _card_purchase(client).json()["data"]
    rows = client.get("/api/purchases", headers=JWT, params={"keywords": TITLE}).json()["data"]
    assert [r["id"] for r in rows] == [created["id"]]
    # The search keeps its shape: the information tab's fields are not in it.
    assert "startDate" not in rows[0]["attributes"]


def test_a_purchase_without_title_or_with_an_unknown_record_is_refused(client) -> None:
    missing = _card_purchase(client, title="")
    assert missing.status_code == 422
    error = missing.json()["errors"][0]
    assert error["code"] == "1017" and error["source"] == {"parameter": "title"}
    body = {
        "data": {
            "attributes": {"title": "Something"},
            "relationships": {"company": {"data": {"id": "99999", "type": "company"}}},
        }
    }
    unknown = client.post("/api/purchases", headers=JWT, json=body)
    assert unknown.status_code == 422
    assert unknown.json()["errors"][0]["source"] == {"parameter": "company"}
    assert _journal(client) == []


def test_the_information_tab_reads_and_merges(client) -> None:
    purchase = _card_purchase(client).json()["data"]["id"]
    tab = client.get(f"/api/purchases/{purchase}/information", headers=JWT).json()["data"]
    assert tab["attributes"]["startDate"] == "2026-01-01"
    assert tab["attributes"]["endDate"] == "2026-12-31"
    body = {"data": {"attributes": {"informationComments": "Card of the Lyon office"}}}
    put = client.put(f"/api/purchases/{purchase}/information", headers=JWT, json=body)
    assert put.status_code == 200, put.text
    again = client.get(f"/api/purchases/{purchase}/information", headers=JWT).json()["data"]
    assert again["attributes"]["informationComments"] == "Card of the Lyon office"
    assert again["attributes"]["title"] == TITLE
    assert client.get("/api/purchases/99999/information", headers=JWT).status_code == 404
    assert client.get("/api/purchases/99999/payments", headers=JWT).status_code == 404


def test_a_seeded_purchase_has_an_information_tab(client) -> None:
    tab = client.get("/api/purchases/3/information", headers=JWT).json()["data"]
    assert tab["relationships"]["company"]["data"]["type"] == "company"
    assert tab["attributes"]["informationComments"] == ""


# ── Payments ─────────────────────────────────────────────────────────────────


def test_put_a_payment_then_read_it(client) -> None:
    purchase = _card_purchase(client).json()["data"]["id"]
    payment = _tab(client, purchase)[2]["id"]
    body = {
        "data": {
            "id": payment,
            "type": "payment",
            "attributes": {
                "amountExcludingTax": 1712.5,
                "amountIncludingTax": 2055.0,
                "state": 5,
                "number": "CARD-2026-03",
                "performedDate": "2026-03-31",
                "informationComments": "12 card lines",
            },
        }
    }
    put = client.put(f"/api/payments/{payment}", headers=JWT, json=body)
    assert put.status_code == 200, put.text
    detail = client.get(f"/api/payments/{payment}", headers=JWT).json()["data"]["attributes"]
    assert detail["amountExcludingTax"] == 1712.5 and detail["state"] == 5
    assert detail["informationComments"] == "12 card lines"
    assert detail["performedDate"] == "2026-03-31"
    tab = client.get(f"/api/purchases/{purchase}/information", headers=JWT).json()["data"]
    assert tab["attributes"]["engagedPaymentsAmountExcludingTax"] == 2000 * 11 + 1712.5
    assert _journal(client)[-1]["action"] == "update_payment"


def test_a_payment_state_the_dictionary_does_not_declare_is_refused(client) -> None:
    body = {"data": {"type": "payment", "attributes": {"state": 9}}}
    response = client.put("/api/payments/1", headers=JWT, json=body)
    assert response.status_code == 422
    assert response.json()["errors"][0]["source"] == {"parameter": "state"}
    assert client.put("/api/payments/99999", headers=JWT, json=body).status_code == 404


def test_a_payment_needs_its_purchase(client) -> None:
    alone = {"data": {"type": "payment", "attributes": {"amountExcludingTax": 10}}}
    response = client.post("/api/payments", headers=JWT, json=alone)
    assert response.status_code == 422
    assert response.json()["errors"][0]["source"] == {"parameter": "purchase"}
    orphan = {
        "data": {
            "type": "payment",
            "attributes": {"amountExcludingTax": 10},
            "relationships": {"purchase": {"data": {"id": "99999", "type": "purchase"}}},
        }
    }
    assert client.post("/api/payments", headers=JWT, json=orphan).status_code == 422


def test_create_then_delete_a_payment(client) -> None:
    purchase = _card_purchase(client).json()["data"]["id"]
    body = {
        "data": {
            "type": "payment",
            "attributes": {"date": "2026-03-15", "amountExcludingTax": 45.0, "state": 3},
            "relationships": {"purchase": {"data": {"id": purchase, "type": "purchase"}}},
        }
    }
    created = client.post("/api/payments", headers=JWT, json=body)
    assert created.status_code == 200, created.text
    payment = created.json()["data"]
    assert payment["attributes"]["amountIncludingTax"] == 54.0
    assert payment["attributes"]["startDate"] == "2026-03-01"
    assert payment["attributes"]["paymentMethod"] == 3  # the purchase's
    assert len(_tab(client, purchase)) == 13
    assert client.delete(f"/api/payments/{payment['id']}", headers=JWT).status_code == 200
    assert client.get(f"/api/payments/{payment['id']}", headers=JWT).status_code == 404
    assert len(_tab(client, purchase)) == 12
    assert [w["action"] for w in _journal(client)][-2:] == ["create_payment", "delete_payment"]


def test_a_seeded_payment_carries_the_detail_fields_and_the_search_does_not(client) -> None:
    detail = client.get("/api/payments/1", headers=JWT).json()["data"]
    attrs = detail["attributes"]
    for key in ("startDate", "endDate", "paymentMethod", "taxRate", "taxRates",
                "forceExpectedDate", "informationComments"):  # fmt: skip
        assert key in attrs, key
    assert detail["relationships"]["files"] == {"data": []}
    assert detail["relationships"]["providerInvoice"] == {"data": None}
    row = client.get("/api/payments", headers=JWT).json()["data"][0]
    assert "informationComments" not in row["attributes"]
    assert set(row["relationships"]) == {"purchase"}
    assert client.get("/api/payments/1/information", headers=JWT).status_code == 404


# ── Documents ────────────────────────────────────────────────────────────────


def test_a_document_attaches_to_a_payment(client) -> None:
    purchase = _card_purchase(client).json()["data"]["id"]
    payment = _tab(client, purchase)[0]["id"]
    response = _upload(client, "payment", payment)
    assert response.status_code == 200, response.text
    document = response.json()["data"]
    assert document["type"] == "document" and document["id"].endswith("_proof")
    assert document["attributes"]["name"] == "receipt-2026-03.pdf"
    assert document["attributes"]["parentType"] == "payment"
    assert document["attributes"]["parentId"] == payment

    detail = client.get(f"/api/payments/{payment}", headers=JWT).json()["data"]
    assert detail["relationships"]["files"]["data"] == [{"id": document["id"], "type": "document"}]
    assert _tab(client, purchase)[0]["attributes"]["numberOfFiles"] == 1

    download = client.get(f"/api/documents/{document['id']}", headers=JWT)
    assert download.status_code == 200
    assert download.content == b"%PDF-1.4 receipt"
    assert download.headers["content-type"].startswith("application/pdf")

    assert client.delete(f"/api/documents/{document['id']}", headers=JWT).status_code == 200
    detail = client.get(f"/api/payments/{payment}", headers=JWT).json()["data"]
    assert detail["relationships"]["files"]["data"] == []
    assert client.get(f"/api/documents/{document['id']}", headers=JWT).status_code == 404
    assert [w["action"] for w in _journal(client)][-2:] == ["create_document", "delete_document"]


def test_a_document_by_url_is_stored_not_fetched(client) -> None:
    response = client.post(
        "/api/documents",
        headers=JWT,
        files={
            "parentType": (None, "purchase"),
            "parentId": (None, "3"),
            "fileUrl": (None, "https://files.example.test/receipts/r-17.pdf"),
        },
    )
    assert response.status_code == 200, response.text
    attrs = response.json()["data"]["attributes"]
    assert attrs["name"] == "r-17.pdf" and attrs["size"] is None
    tab = client.get("/api/purchases/3/information", headers=JWT).json()["data"]
    assert tab["relationships"]["files"]["data"][0]["type"] == "document"


def test_a_bad_parent_is_refused(client) -> None:
    wrong_type = _upload(client, "Payment", "1")  # case-sensitive
    assert wrong_type.status_code == 422
    assert wrong_type.json()["errors"][0]["source"] == {"parameter": "parentType"}
    missing = _upload(client, "payment", "99999")
    assert missing.status_code == 422
    assert missing.json()["errors"][0]["source"] == {"parameter": "parentId"}
    no_file = client.post(
        "/api/documents",
        headers=JWT,
        files={"parentType": (None, "payment"), "parentId": (None, "1")},
    )
    assert no_file.status_code == 422
    assert _journal(client) == []


def test_writes_need_credentials(client) -> None:
    assert client.post("/api/purchases", json={}).status_code == 401
    assert client.put("/api/payments/1", json={}).status_code == 401
    assert client.post("/api/documents", data={"parentType": "payment"}).status_code == 401


# ── The dictionary ───────────────────────────────────────────────────────────


def test_the_dictionary_declares_the_payment_codes(client) -> None:
    setting = client.get("/api/application/dictionary", headers=JWT).json()["data"]["setting"]
    assert [e["id"] for e in setting["state"]["payment"]] == [0, 3, 1, 6, 4, 5, 2]
    assert {"id": 41, "value": "Management: expenses"} in setting["typeOf"]["purchase"]
    assert {e["id"]: e["value"] for e in setting["paymentMethod"]}[3] == "Card"
    assert [e["id"] for e in setting["state"]["purchase"]] == [1]


def test_agencies_carry_their_name(client) -> None:
    rows = client.get("/api/agencies", headers=JWT).json()["data"]
    assert rows and all(r["attributes"]["name"] for r in rows)
