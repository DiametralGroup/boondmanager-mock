"""Records created, changed and deleted (records.py)."""

from __future__ import annotations

import pytest

import boondmanager_mock as mock
from boondmanager_mock.records import RECORDS
from tests.conftest import ADMIN, JWT

TABBED = [s for s in RECORDS if s.tab]


def body(kind: str, attributes=None, relationships=None, item_id=None):
    data = {"type": kind, "attributes": attributes or {}}
    if item_id is not None:
        data["id"] = item_id
    if relationships is not None:
        data["relationships"] = {
            k: {"data": None if v is None else {"id": v[1], "type": v[0]}}
            for k, v in relationships.items()
        }
    return {"data": data}


#: The smallest creation of each type, with one relationship at least where one is required.
SMALLEST = {
    "company": ({"name": "Northwind"}, {}),
    "contact": ({"firstName": "Ada", "lastName": "Martin"}, {"company": ("company", "1")}),
    "opportunity": ({"title": "A new need"}, {}),
    "project": ({"typeOf": 1}, {}),
    "order": ({"number": "PO-1"}, {"project": ("project", "1")}),
    "candidate": ({"firstName": "Lou", "lastName": "Petit"}, {}),
    "resource": (
        {"firstName": "Sam", "lastName": "Roux", "email1": "sam.roux@example.com"},
        {"agency": ("agency", "1"), "mainManager": ("resource", "2")},
    ),
    "action": ({"typeOf": 1, "text": "A call"}, {"dependsOn": ("contact", "1")}),
    "delivery": ({}, {"project": ("project", "1"), "dependsOn": ("resource", "7")}),
}


def tab(spec, item_id):
    return f"/api/{spec.path}/{item_id}" + ("/information" if spec.tab else "")


@pytest.mark.parametrize("spec", RECORDS, ids=lambda s: s.type)
def test_a_record_is_created_read_changed_and_deleted(client, spec):
    attributes, relations = SMALLEST[spec.type]
    listed = set(mock.state.dataset[spec.key][0]["attributes"])
    created = client.post(
        f"/api/{spec.path}", json=body(spec.type, attributes, relations), headers=JWT
    )
    assert created.status_code == 200, created.text
    record = created.json()["data"]
    new_id = record["id"]
    assert record["type"] == spec.type
    assert attributes.items() <= record["attributes"].items()
    for name, (kind, target) in relations.items():
        assert record["relationships"][name]["data"] == {"id": target, "type": kind}

    # the search and the profile keep their shape: no attribute of the tab leaks into them
    assert set(mock.state.dataset[spec.key][-1]["attributes"]) == listed

    texts = [name for name, kind in spec.attributes.items() if kind == "text"]
    text = next((name for name in texts if name not in listed), texts[0])
    changed = client.put(
        tab(spec, new_id), json=body(spec.type, {text: "changed"}, item_id=new_id), headers=JWT
    )
    assert changed.status_code == 200, changed.text
    if spec.tab:
        read = client.get(tab(spec, new_id), headers=JWT).json()["data"]
        assert read["attributes"][text] == "changed"
        assert attributes.items() <= read["attributes"].items()

    assert client.delete(f"/api/{spec.path}/{new_id}", headers=JWT).status_code == 200
    assert client.get(f"/api/{spec.path}/{new_id}", headers=JWT).status_code == 404
    again = client.post(
        f"/api/{spec.path}", json=body(spec.type, attributes, relations), headers=JWT
    )
    assert int(again.json()["data"]["id"]) > int(new_id)  # an id is never reused

    actions = [w["action"] for w in client.get("/__admin/writes", headers=ADMIN).json()["writes"]]
    assert actions == [f"{verb}_{spec.type}" for verb in ("create", "update", "delete", "create")]


@pytest.mark.parametrize("spec", RECORDS, ids=lambda s: s.type)
def test_a_missing_requirement_is_refused_and_nothing_is_written(client, spec):
    attributes, relations = SMALLEST[spec.type]
    before = len(mock.state.dataset[spec.key])
    for name in spec.required:
        sent = {k: v for k, v in attributes.items() if k != name}
        answer = client.post(
            f"/api/{spec.path}", json=body(spec.type, sent, relations), headers=JWT
        )
        assert (answer.status_code, answer.json()["errors"][0]["source"]) == (
            422,
            {"parameter": name},
        )
    for name in spec.required_relations:
        sent = {k: v for k, v in relations.items() if k != name}
        answer = client.post(
            f"/api/{spec.path}", json=body(spec.type, attributes, sent), headers=JWT
        )
        assert (answer.status_code, answer.json()["errors"][0]["source"]) == (
            422,
            {"parameter": name},
        )
    assert len(mock.state.dataset[spec.key]) == before
    assert mock.state.writes == []


@pytest.mark.parametrize(
    ("attributes", "relations", "parameter"),
    [
        ({"nmae": "x"}, None, "nmae"),
        ({"state": "1"}, None, "state"),
        ({"staff": True}, None, "staff"),
        ({"name": ""}, None, "name"),
        ({}, {"mainManager": ("resource", "9999")}, "mainManager"),
        ({}, {"mainManager": ("contact", "1")}, "mainManager"),
        ({}, {"friend": ("contact", "1")}, "friend"),
    ],
)
def test_a_wrong_change_is_refused_whole(client, attributes, relations, parameter):
    before = client.get("/api/companies/1/information", headers=JWT).json()["data"]
    sent = body("company", {"town": "Lille", **attributes}, relations, item_id="1")
    answer = client.put("/api/companies/1/information", json=sent, headers=JWT)
    assert (answer.status_code, answer.json()["errors"][0]["source"]) == (
        422,
        {"parameter": parameter},
    )
    assert client.get("/api/companies/1/information", headers=JWT).json()["data"] == before


def test_what_a_write_puts_on_the_two_observed_tabs_is_read_back(client):
    client.put(
        "/api/companies/1/information",
        json=body(
            "company",
            {"vatNumber": "FR00123", "town": "Lille"},
            {"parentCompany": ("company", "2")},
            "1",
        ),
        headers=JWT,
    )
    company = client.get("/api/companies/1/information", headers=JWT).json()["data"]
    assert (company["attributes"]["vatNumber"], company["attributes"]["town"]) == (
        "FR00123",
        "Lille",
    )
    assert company["relationships"]["parentCompany"]["data"] == {"id": "2", "type": "company"}
    parent = client.get("/api/companies/2/information", headers=JWT).json()["data"]
    assert {"id": "1", "type": "company"} in parent["relationships"]["subsidiaries"]["data"]

    client.put(
        "/api/resources/7/information",
        json=body("resource", {"function": "Lead"}, None, "7"),
        headers=JWT,
    )
    assert (
        client.get("/api/resources/7/information", headers=JWT).json()["data"]["attributes"][
            "function"
        ]
        == "Lead"
    )


def test_a_relationship_is_emptied_unless_it_is_required(client):
    emptied = body("contact", {}, {"mainManager": None}, "1")
    answer = client.put("/api/contacts/1/information", json=emptied, headers=JWT)
    assert answer.json()["data"]["relationships"]["mainManager"] == {"data": None}
    refused = client.put(
        "/api/contacts/1/information", json=body("contact", {}, {"company": None}, "1"), headers=JWT
    )
    assert refused.status_code == 422


def test_the_body_must_name_the_record_it_changes(client):
    for sent in (
        body("contact", {"town": "x"}, None, "2"),
        body("company", {"town": "x"}, None, "1"),
    ):
        assert client.put("/api/contacts/1/information", json=sent, headers=JWT).status_code == 422


@pytest.mark.parametrize("spec", RECORDS, ids=lambda s: s.type)
def test_a_write_is_authenticated_injected_and_404_as_any_route(client, spec):
    assert client.post(f"/api/{spec.path}", json=body(spec.type)).status_code == 401
    assert client.delete(f"/api/{spec.path}/1").status_code == 401
    assert (
        client.put(
            tab(spec, "99999"), json=body(spec.type, {}, None, "99999"), headers=JWT
        ).status_code
        == 404
    )
    assert client.delete(f"/api/{spec.path}/99999", headers=JWT).status_code == 404
    client.post(
        "/__admin/failures",
        json={"kind": "error", "scope": f"/api/{spec.path}*", "status": 500},
        headers=ADMIN,
    )


def test_a_purchase_is_deleted_and_a_reset_forgets_every_write(client):
    assert client.delete("/api/purchases/1", headers=JWT).status_code == 200
    client.put(
        "/api/contacts/1/information", json=body("contact", {"fax": "1"}, None, "1"), headers=JWT
    )
    mock.state.reset()
    assert client.get("/api/purchases/1", headers=JWT).status_code == 200
    assert (
        client.get("/api/contacts/1/information", headers=JWT).json()["data"]["attributes"]["fax"]
        == ""
    )
