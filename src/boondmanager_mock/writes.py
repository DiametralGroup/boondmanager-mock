"""Write routes: draft invoices, validation of timesheets and expenses, deliveries.

Shapes and paths are the vendor's, taken from the official RAML
(https://doc.boondmanager.com/api-externe/, retrieved 2026-12-06):

  POST   /api/invoices?method=legacy        create an invoice (a DRAFT, state 0)
  DELETE /api/invoices/{id}                  delete an invoice
  POST   /api/times-reports/{id}/validate    ?expectedValidator=<resource id>
  POST   /api/times-reports/{id}/unvalidate  ?expectedValidator=
  POST   /api/times-reports/{id}/reject      ?expectedValidator=&reason=&rejectTypeOf=
  POST   /api/expenses-reports/{id}/validate | unvalidate | reject   (same)
  GET    /api/expenses-reports/{id}          the report an expense row belongs to,
                                             with its lines (`actualExpenses`)
  POST   /api/expenses-reports               create a person's report for a month
  PUT    /api/expenses-reports/{id}          set its lines (`actualExpenses`)
  GET    /api/resources/{id}/expenses-reports   a person's reports
  GET    /api/agencies/{id}/activity-expenses   an agency's expense types

The last five are taken from the public OpenAPI
(https://doc.boondmanager.com/api-externe/, read 2026-12-18) and were NOT
observed on a tenant: what a `PUT` does to lines it is not sent, the length a
title may have, what `tax` means and whether a submitted report may be changed
are the mock's assumptions (docs/UNVERIFIED-FIELDS.md).

`/api/expenses-reports/{id}` is a detail the real API serves and the mock did
not: validation is decided on the REPORT, never on one expense line, and a line
only carries its report's state (`expensesReport.state`).

What is NOT the vendor's, and lives outside `/api` and outside the contract:

  GET /__fixtures/deliveries     the list of deliveries. The vendor has none
                                 (`GET /api/deliveries` answers 405, probed);
                                 this one is an affordance for tests, and
                                 `GET /api/deliveries` KEEPS answering 405.
  GET /__admin/writes            the journal of every write the mock accepted.

State machine (states are the vendor's strings, see docs/UNVERIFIED-FIELDS.md
for what is assumed rather than observed):

    savedAndNoValidation --(submitted by the person, not served)--> waitingForValidation
    waitingForValidation --validate--> validated --unvalidate--> waitingForValidation
    waitingForValidation --reject----> rejected

A transition from any other state is refused with a 422 business error.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .envelope import envelope, envelope_detail, paginate
from .errors import error
from .included import build_included
from .models import (
    ERROR_RESPONSES,
    AgencyActivityExpenses,
    Invoice,
    ItemEnvelope,
    ListEnvelope,
    ResourceExpensesReport,
    TimesReport,
)
from .models.entities import ExpensesReportProfile
from .settings import settings
from .state import state

VAT_RATE = 0.20
REJECT_TYPES = ("correctionForPreviousValidator", "correctionForAllValidators", "definitiveRefusal")
INVOICE_DRAFT = 0
#: Business code of a transition the report's state forbids. NOT observed on a
#: real tenant (docs/UNVERIFIED-FIELDS.md): the status (422) and the envelope
#: are the vendor's, the code is the mock's assumption.
CODE_BAD_STATE = "1018"
CODE_OVER_CAP = "4324"  # documented in the RAML: the order would exceed its ordered turnover
#: Documented in the public OpenAPI: one report per person and month.
CODE_REPORT_EXISTS = "3804"
DRAFT_REPORT = "savedAndNoValidation"
TERM = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ACTIVITY_TYPES = ("production", "absence", "internal")
#: The attributes a line of `actualExpenses` carries, in GET and PUT alike.
_LINE_FIELDS = (
    "startDate", "number", "title", "currency", "exchangeRate", "numberOfKilometers",
    "amountIncludingTax", "tax", "reinvoiced", "isKilometricExpense", "activityType",
    "expenseType", "guestResources", "guestResourcesManual", "guestContacts",
    "guestContactsManual", "guestCandidates", "guestCandidatesManual",
)  # fmt: skip
#: What a PUT line may carry ("Create" and "Update" items of the OpenAPI,
#: `additionalProperties: false`): the fields above, its relations, and `id`.
_PUT_FIELDS = frozenset(_LINE_FIELDS) | {"id", "delivery", "batch", "project"}
_PUT_REQUIRED = (
    "startDate", "number", "title", "reinvoiced", "isKilometricExpense", "activityType",
    "expenseType", "delivery", "batch", "project",
)  # fmt: skip
#: The expense types of an agency's settings. The same for every agency here;
#: at the vendor each agency has its own. One is no longer in use (`state`
#: false), as a tenant's history always has.
EXPENSE_TYPES: tuple[tuple[int, str, float, bool], ...] = (
    (1, "Meals", 10.0, True),
    (2, "Transport", 10.0, True),
    (3, "Accommodation", 10.0, True),
    (4, "Toll & fuel", 20.0, True),
    (5, "Parking", 20.0, True),
    (6, "Software", 20.0, True),
    (7, "Telephone (old)", 20.0, False),
)

Guard = Callable[[str, dict[str, str]], JSONResponse | None]


def _validator_error(param: str, detail: str = "Missing required attribute") -> JSONResponse:
    return error(422, f"1017 - {detail}", code="1017", source={"parameter": param})


def _find(key: str, item_id: str) -> dict[str, Any] | None:
    for item in state.dataset.get(key, []):
        if item["id"] == item_id:
            return item  # type: ignore[no-any-return]
    return None


def _journal(
    action: str, path: str, params: dict[str, str], body: Any, result: dict[str, Any]
) -> None:
    state.writes.append({"action": action, "path": path, "params": params, "body": body, **result})


async def _body(request: Request) -> dict[str, Any]:
    if request.headers.get("content-length") in (None, "0"):
        return {}
    try:
        parsed = await request.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _validator(
    params: dict[str, str], body: dict[str, Any]
) -> tuple[str | None, JSONResponse | None]:
    """`expectedValidator` — required by the RAML, query or body, an existing resource."""
    raw = params.get("expectedValidator", (body.get("data") or {}).get("expectedValidator"))
    if raw is None or str(raw) == "":
        return None, _validator_error("expectedValidator")
    if _find("resources", str(raw)) is None:
        return None, _validator_error("expectedValidator", "Wrong or missing attribute")
    return str(raw), None


def _expense_report_ids() -> list[str]:
    seen: dict[str, None] = {}
    for line in state.dataset.get("expenses", []):
        seen.setdefault(line["attributes"]["expensesReport"]["id"], None)
    return sorted(seen, key=int)


def _created_head(report_id: str) -> dict[str, Any] | None:
    return next((r for r in state.created_expenses_reports if r["id"] == report_id), None)


def _report_lines(report_id: str) -> list[dict[str, Any]]:
    return [
        line
        for line in state.dataset.get("expenses", [])
        if line["attributes"]["expensesReport"]["id"] == report_id
    ]


def _report_heads() -> dict[str, dict[str, Any]]:
    """Every report: the dataset's, through their lines, and the created ones."""
    heads: dict[str, dict[str, Any]] = {}
    for line in state.dataset.get("expenses", []):
        embedded = line["attributes"]["expensesReport"]
        heads.setdefault(embedded["id"], embedded)
    for head in state.created_expenses_reports:
        heads.setdefault(head["id"], head)
    return heads


def _actual_expense(line: dict[str, Any]) -> dict[str, Any]:
    """A line as `actualExpenses` renders it: relations by id, `{data: null}` when none."""
    attrs = line["attributes"]
    out: dict[str, Any] = {"id": line["id"]}
    for key in _LINE_FIELDS:
        if key in attrs:
            out[key] = attrs[key]
    for relation in ("delivery", "batch", "project"):
        value = attrs.get(relation)
        out[relation] = value if isinstance(value, dict) and value.get("id") else {"data": None}
    if attrs.get("file"):
        out["file"] = attrs["file"]
    return out


def expenses_report(report_id: str) -> dict[str, Any] | None:
    """The report as a resource, rebuilt from the lines that carry it."""
    lines = _report_lines(report_id)
    head = _created_head(report_id)
    if not lines and head is None:
        return None
    embedded = head or lines[0]["attributes"]["expensesReport"]
    resource = embedded.get("resource") or {}
    agency = embedded.get("agency") or {}
    relationships: dict[str, Any] = {}
    if resource:
        relationships["resource"] = {"data": {"id": resource["id"], "type": "resource"}}
    if agency:
        relationships["agency"] = {"data": {"id": agency["id"], "type": "agency"}}
    return {
        "id": report_id,
        "type": "expensesreport",
        "attributes": {
            "term": embedded["term"],
            "state": embedded["state"],
            "advance": embedded.get("advance", 0.0),
            "numberOfExpenses": len(lines),
            "totalIncludingTax": round(
                sum(line["attributes"]["amountIncludingTax"] for line in lines), 2
            ),
            "closed": False,
            "actualExpenses": [
                _actual_expense(line)
                for line in sorted(
                    lines, key=lambda x: (x["attributes"].get("number", 0), int(x["id"]))
                )
            ],
        },
        "relationships": relationships,
    }


def _set_expense_report_state(report_id: str, new_state: str) -> None:
    for line in state.dataset.get("expenses", []):
        if line["attributes"]["expensesReport"]["id"] == report_id:
            line["attributes"]["expensesReport"]["state"] = new_state
    if (head := _created_head(report_id)) is not None:
        head["state"] = new_state
    state.invalidate_caches()


def _adjust_order(order_id: str, delta: float) -> None:
    """Move the order's invoiced figures by `delta` (a draft counts, as at the vendor)."""
    order = _find("orders", order_id)
    if order is None:
        return
    attrs = order["attributes"]
    attrs["turnoverInvoicedExcludingTax"] = round(attrs["turnoverInvoicedExcludingTax"] + delta, 2)
    attrs["deltaInvoicedExcludingTax"] = round(
        attrs["turnoverOrderedExcludingTax"] - attrs["turnoverInvoicedExcludingTax"], 2
    )


def _reject_reason(
    params: dict[str, str], body: dict[str, Any]
) -> tuple[dict[str, Any], JSONResponse | None]:
    """`reason` and `rejectTypeOf` of a rejection (query or body, like the RAML)."""
    data = body.get("data") or {}
    reason = params.get("reason", data.get("reason"))
    kind = params.get("rejectTypeOf", data.get("rejectTypeOf", REJECT_TYPES[0]))
    if not reason:
        return {}, _validator_error("reason")
    if kind not in REJECT_TYPES:
        return {}, _validator_error("rejectTypeOf", "Wrong or missing attribute")
    return {"reason": reason, "rejectTypeOf": kind}, None


def _report_of(resource_id: str, term: str) -> str | None:
    for report_id, head in _report_heads().items():
        if (head.get("resource") or {}).get("id") == resource_id and head["term"] == term:
            return report_id
    return None


def _new_report_head(resource: dict[str, Any], term: str) -> dict[str, Any]:
    """The report a `POST` creates: a draft, the person's agency, no line."""
    ids = [int(i) for i in _report_heads()]
    attrs = resource["attributes"]
    agency_ref = ((resource.get("relationships") or {}).get("agency") or {}).get("data") or {}
    agency = _find("agencies", str(agency_ref.get("id", "")))
    head: dict[str, Any] = {
        "id": str(max(ids, default=0) + 1),
        "term": term,
        "state": DRAFT_REPORT,
        "ratePerKilometerType": {"reference": 3, "name": "Barème 5 CV", "amount": 0.548},
        "advance": 0.0,
        "resource": {
            "id": resource["id"],
            "lastName": attrs.get("lastName", ""),
            "firstName": attrs.get("firstName", ""),
        },
    }
    if agency is not None:
        head["agency"] = {"id": agency["id"], "name": agency["attributes"]["name"]}
    return head


def _line_error(index: int, field: str, detail: str = "Wrong or missing attribute") -> JSONResponse:
    return error(
        422,
        f"1017 - {detail}",
        code="1017",
        source={"pointer": f"/data/attributes/actualExpenses/{index}/{field}"},
    )


def _check_lines(  # noqa: PLR0911, PLR0912 — one refusal per rule of the OpenAPI
    sent: list[Any], own: dict[str, dict[str, Any]], types: dict[int, Any]
) -> JSONResponse | None:
    """Refuse a PUT body the OpenAPI's item schemas refuse, before anything changes."""
    seen: set[str] = set()
    for index, item in enumerate(sent):
        if not isinstance(item, dict):
            return _line_error(index, "")
        unknown = sorted(set(item) - _PUT_FIELDS)
        if unknown:
            return _line_error(index, unknown[0], "Unknown attribute")
        missing = [key for key in _PUT_REQUIRED if key not in item]
        if missing:
            return _line_error(index, missing[0], "Missing required attribute")
        if "id" in item:
            if str(item["id"]) not in own or str(item["id"]) in seen:
                return _line_error(index, "id")
            seen.add(str(item["id"]))
        if not isinstance(item["startDate"], str) or not DATE.match(item["startDate"]):
            return _line_error(index, "startDate")
        if not isinstance(item["title"], str):
            return _line_error(index, "title")
        if item["activityType"] not in ACTIVITY_TYPES:
            return _line_error(index, "activityType")
        kind = item["expenseType"]
        if not isinstance(kind, dict):
            return _line_error(index, "expenseType")
        if "reference" in kind:
            if kind["reference"] not in types:
                return _line_error(index, "expenseType")
        elif not (kind.get("data", "") is None and item["isKilometricExpense"] is True):
            return _line_error(index, "expenseType")
        for relation in ("delivery", "batch", "project"):
            value = item[relation]
            if not isinstance(value, dict) or not ("id" in value or value.get("data", "") is None):
                return _line_error(index, relation)
        for number in ("amountIncludingTax", "tax", "exchangeRate", "numberOfKilometers"):
            if number in item and not isinstance(item[number], int | float):
                return _line_error(index, number)
    return None


def _line_attributes(item: dict[str, Any], types: dict[int, Any]) -> dict[str, Any]:
    """The stored attributes of a PUT line: its fields, its type resolved, its relations by id."""
    attributes = {k: item[k] for k in _LINE_FIELDS if k in item and k != "expenseType"}
    kind = item["expenseType"]
    if "reference" in kind:
        reference, name, rate, _active = types[kind["reference"]]
        attributes["expenseType"] = {"reference": reference, "taxRate": rate, "name": name}
    attributes.setdefault("currency", 0)
    attributes.setdefault("exchangeRate", 1.0)
    attributes.setdefault("amountIncludingTax", 0.0)
    for relation in ("delivery", "batch", "project"):
        value = item[relation]
        if "id" in value:
            attributes[relation] = {"id": str(value["id"])}
    return attributes


@dataclass(frozen=True)
class _Kind:
    """A document that goes through validation: how to read it, set its state, include it."""

    path: str
    label: str
    get: Callable[[str], dict[str, Any] | None]
    put: Callable[[str, str], None]
    included: Callable[[str], list[dict[str, Any]] | None]


def _put_times_report(item_id: str, new_state: str) -> None:
    report = _find("times_reports", item_id)
    assert report is not None
    report["attributes"]["state"] = new_state
    report["attributes"]["closed"] = new_state == "validated"
    state.invalidate_caches()


def _included_times_report(item_id: str) -> list[dict[str, Any]] | None:
    report = _find("times_reports", item_id)
    if report is None:
        return None
    return build_included([report], state.dataset, "times_reports", state.entity_index())


_TIMES_REPORTS = _Kind(
    "times-reports",
    "Timesheet",
    lambda i: _find("times_reports", i),
    _put_times_report,
    _included_times_report,
)
_EXPENSES_REPORTS = _Kind(
    "expenses-reports",
    "Expenses report",
    expenses_report,
    _set_expense_report_state,
    lambda _i: None,
)


def _parse_invoice(
    params: dict[str, str], body: dict[str, Any]
) -> tuple[dict[str, Any], float] | JSONResponse:
    """The order and the total of the invoice to create, or the refusal."""
    data = body.get("data") or {}
    order_ref = ((data.get("relationships") or {}).get("order") or {}).get("data") or {}
    order = _find("orders", str(order_ref.get("id", "")))
    if order is None:
        return _validator_error("order", "Wrong or missing attribute")
    if params.get("method", "legacy") not in ("legacy", "billableItems", "cart"):
        return _validator_error("method", "Wrong or missing attribute")
    records = (data.get("attributes") or {}).get("invoiceRecords") or []
    if not isinstance(records, list) or not records:
        return _validator_error("invoiceRecords")
    total = 0.0
    for record in records:
        try:
            total += float(record["amountExcludingTax"]) * float(record.get("quantity", 1))
        except (KeyError, TypeError, ValueError):
            return _validator_error("invoiceRecords", "Wrong or missing attribute")
    total = round(total, 2)
    attrs = order["attributes"]
    if total + attrs["turnoverInvoicedExcludingTax"] > attrs["turnoverOrderedExcludingTax"]:
        return error(
            422,
            f"{CODE_OVER_CAP} - This invoice cannot be created because it would exceed "
            "the ordered turnover of a capped order",
            code=CODE_OVER_CAP,
            source={"parameter": "invoiceRecords"},
        )
    return order, total


def _new_invoice(order: dict[str, Any], total: float, attrs_in: dict[str, Any]) -> dict[str, Any]:
    """A draft invoice (state 0) on `order`, ready to append."""
    invoices = state.dataset["invoices"]
    attrs_o = order["attributes"]
    new_id = str(max((int(i["id"]) for i in invoices), default=0) + 1)
    start = attrs_in.get("startDate") or attrs_o["date"]
    invoice = {
        "id": new_id,
        "type": "invoice",
        "attributes": {
            "date": attrs_in.get("date") or start,
            "expectedPaymentDate": attrs_in.get("expectedPaymentDate") or start,
            "turnoverInvoicedExcludingTax": total,
            "turnoverInvoicedIncludingTax": round(total * (1 + VAT_RATE), 2),
            "isCreditNote": bool(attrs_in.get("isCreditNote", False)),
            "reference": attrs_in.get("reference") or "",
            "state": INVOICE_DRAFT,
            "selfBilling": False,
            "sendingState": 0,
            "refuseReason": "",
            "providerId": "",
            "providerUrl": "",
            "taxReportState": 0,
            "currency": 0,
            "exchangeRate": 1.0,
            "currencyAgency": 0,
            "exchangeRateAgency": 1.0,
            "paymentMethod": attrs_in.get("paymentMethod", 1),
            "closed": False,
            "totalPayableIncludingTax": round(total * (1 + VAT_RATE), 2),
            "creationDate": _now(),
            "updateDate": _now(),
            "startDate": start,
            "endDate": attrs_in.get("endDate") or start,
            "performedPaymentDate": "",
            "canSendWithPeppol": False,
            "canSendWithDgfip": False,
            "canSendWithPennylane": False,
        },
        "relationships": {
            "order": {"data": {"id": order["id"], "type": "order"}},
            "schedule": {"data": None},
        },
    }
    return invoice


def register(
    api: APIRouter, check_auth: Callable[[Request], JSONResponse | None], guard: Guard
) -> None:
    """Attach the write routes to the `/api` router.

    `guard` is the application's single dispatch point for injected failures,
    so a write is subject to `rate_limit`, `latency`, `status` and
    `auth_reject` exactly like a read.
    """

    def _gate(request: Request, path: str) -> JSONResponse | None:
        if (injected := guard(path, dict(request.query_params))) is not None:
            return injected
        return check_auth(request)

    # ── Timesheets (CRA) and expenses reports: one state machine ────────────

    def _transition(kind: _Kind, action: str, source: str, target: str) -> Callable[..., Any]:
        async def _handler(request: Request, item_id: str) -> JSONResponse:
            path = f"/api/{kind.path}/{item_id}/{action}"
            if (blocked := _gate(request, path)) is not None:
                return blocked
            if kind.path in settings.forbidden_collections:
                return error(403, request=request)
            if kind.get(item_id) is None:
                return error(404, request=request)
            body = await _body(request)
            params = dict(request.query_params)
            validator, refused = _validator(params, body)
            if refused is None and action == "reject":
                extra, refused = _reject_reason(params, body)
            else:
                extra = {}
            if refused is not None:
                return refused
            current = kind.get(item_id)["attributes"]["state"]  # type: ignore[index]
            if current != source:
                return error(
                    422,
                    f"{CODE_BAD_STATE} - {kind.label} is {current}, not {source}",
                    code=CODE_BAD_STATE,
                    source={"parameter": "state"},
                )
            kind.put(item_id, target)
            _journal(
                action,
                path,
                params,
                body or None,
                {
                    "collection": kind.path,
                    "id": item_id,
                    "from": current,
                    "to": target,
                    "validator": validator,
                    **extra,
                },
            )
            return JSONResponse(envelope_detail(kind.get(item_id) or {}, kind.included(item_id)))

        return _handler

    for kind, model in (
        (_TIMES_REPORTS, TimesReport),
        (_EXPENSES_REPORTS, ExpensesReportProfile),
    ):
        for action, source, target in (
            ("validate", "waitingForValidation", "validated"),
            ("unvalidate", "validated", "waitingForValidation"),
            ("reject", "waitingForValidation", "rejected"),
        ):
            api.post(
                f"/{kind.path}/{{item_id}}/{action}",
                name=f"{action}_{kind.path.replace('-', '_')}",
                response_model=ItemEnvelope[model],  # type: ignore[valid-type]
                responses=ERROR_RESPONSES,
                summary=f"{action.capitalize()}: {kind.label.lower()}",
            )(_transition(kind, action, source, target))

    @api.get(
        "/expenses-reports/{item_id}",
        name="get_expenses_report",
        response_model=ItemEnvelope[ExpensesReportProfile],
        responses=ERROR_RESPONSES,
        summary="Profile: expenses report",
    )
    def get_expenses_report(request: Request, item_id: str) -> JSONResponse:
        if (blocked := _gate(request, f"/api/expenses-reports/{item_id}")) is not None:
            return blocked
        report = expenses_report(item_id)
        if report is None:
            return error(404, request=request)
        return JSONResponse(envelope_detail(report))

    _register_expenses_reports(api, _gate)

    # ── Invoices: a draft, and its deletion ─────────────────────────────────

    @api.post(
        "/invoices",
        name="create_invoice",
        response_model=ItemEnvelope[Invoice],
        responses=ERROR_RESPONSES,
        summary="Create an invoice (always a draft)",
    )
    async def create_invoice(request: Request) -> JSONResponse:
        if (blocked := _gate(request, "/api/invoices")) is not None:
            return blocked
        params = dict(request.query_params)
        body = await _body(request)
        parsed = _parse_invoice(params, body)
        if isinstance(parsed, JSONResponse):
            return parsed
        order, total = parsed
        attrs_in = (body.get("data") or {}).get("attributes") or {}
        invoice = _new_invoice(order, total, attrs_in)
        state.dataset["invoices"].append(invoice)
        _adjust_order(order["id"], total)
        state.invalidate_caches()
        _journal(
            "create_invoice",
            "/api/invoices",
            params,
            body,
            {"collection": "invoices", "id": invoice["id"], "order": order["id"], "total": total},
        )
        return JSONResponse(
            envelope_detail(
                invoice,
                build_included([invoice], state.dataset, "invoices", state.entity_index()),
            )
        )

    @api.delete(
        "/invoices/{item_id}",
        name="delete_invoice",
        response_model=None,
        responses=ERROR_RESPONSES,
        summary="Delete an invoice (a draft only)",
    )
    def delete_invoice(request: Request, item_id: str) -> JSONResponse:
        if (blocked := _gate(request, f"/api/invoices/{item_id}")) is not None:
            return blocked
        invoice = _find("invoices", item_id)
        if invoice is None:
            return error(404, request=request)
        if invoice["attributes"]["state"] != INVOICE_DRAFT:
            return error(
                422,
                f"{CODE_BAD_STATE} - Only a draft invoice can be deleted",
                code=CODE_BAD_STATE,
                source={"parameter": "state"},
            )
        order_id = invoice["relationships"]["order"]["data"]["id"]
        state.hard_delete("invoices", item_id)
        _adjust_order(order_id, -invoice["attributes"]["turnoverInvoicedExcludingTax"])
        _journal(
            "delete_invoice",
            f"/api/invoices/{item_id}",
            dict(request.query_params),
            None,
            {"collection": "invoices", "id": item_id, "order": order_id},
        )
        return JSONResponse(envelope_detail(invoice))


def _now() -> str:
    from datetime import datetime

    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def deliveries_fixture() -> dict[str, Any]:
    """The list of deliveries, in the list envelope — a mock affordance (module docstring)."""
    items = list(state.dataset.get("deliveries", []))
    return envelope(
        items, len(items), build_included(items, state.dataset, "deliveries", state.entity_index())
    )


__all__ = ["deliveries_fixture", "expenses_report", "register"]


def _register_expenses_reports(  # noqa: PLR0915 — four routes, each a closure on `gate`
    api: APIRouter, gate: Callable[[Request, str], JSONResponse | None]
) -> None:
    """Expenses reports: creation, lines, a person's list, an agency's types."""

    @api.post(
        "/expenses-reports",
        name="create_expenses_report",
        response_model=ItemEnvelope[ExpensesReportProfile],
        responses=ERROR_RESPONSES,
        summary="Create a person's expenses report for a month (a draft)",
    )
    async def create_expenses_report(request: Request) -> JSONResponse:
        if (blocked := gate(request, "/api/expenses-reports")) is not None:
            return blocked
        body = await _body(request)
        data = body.get("data") or {}
        term = str((data.get("attributes") or {}).get("term") or "")
        if not TERM.match(term):
            return _validator_error("term", "Wrong or missing attribute")
        resource_ref = ((data.get("relationships") or {}).get("resource") or {}).get("data") or {}
        resource = _find("resources", str(resource_ref.get("id", "")))
        if resource is None:
            return _validator_error("resource", "Wrong or missing attribute")
        if _report_of(resource["id"], term) is not None:
            return error(
                422,
                f"{CODE_REPORT_EXISTS} - An expenses already exists for this term and resource",
                code=CODE_REPORT_EXISTS,
                source={"parameter": "term"},
            )
        head = _new_report_head(resource, term)
        state.created_expenses_reports.append(head)
        state.invalidate_caches()
        _journal(
            "create_expenses_report",
            "/api/expenses-reports",
            {},
            body,
            {"collection": "expenses-reports", "id": head["id"], "resource": resource["id"]},
        )
        return JSONResponse(envelope_detail(expenses_report(head["id"]) or {}))

    @api.put(
        "/expenses-reports/{item_id}",
        name="update_expenses_report",
        response_model=ItemEnvelope[ExpensesReportProfile],
        responses=ERROR_RESPONSES,
        summary="Set an expenses report's lines (`actualExpenses`, replaced)",
    )
    async def update_expenses_report(request: Request, item_id: str) -> JSONResponse:
        path = f"/api/expenses-reports/{item_id}"
        if (blocked := gate(request, path)) is not None:
            return blocked
        report = expenses_report(item_id)
        if report is None:
            return error(404, request=request)
        current = report["attributes"]["state"]
        if current != DRAFT_REPORT:
            return error(
                422,
                f"{CODE_BAD_STATE} - Expenses report is {current}, not {DRAFT_REPORT}",
                code=CODE_BAD_STATE,
                source={"parameter": "state"},
            )
        body = await _body(request)
        sent = ((body.get("data") or {}).get("attributes") or {}).get("actualExpenses")
        if not isinstance(sent, list):
            return _validator_error("actualExpenses")
        head = _report_heads()[item_id]
        if _created_head(item_id) is None:
            # A report the dataset holds through its lines keeps existing when a
            # PUT leaves it none, as the vendor's report would.
            state.created_expenses_reports.append(head)
        types = {t[0]: t for t in EXPENSE_TYPES if t[3]}
        own = {line["id"]: line for line in _report_lines(item_id)}
        checked = _check_lines(sent, own, types)
        if isinstance(checked, JSONResponse):
            return checked
        kept_ids = {str(item["id"]) for item in sent if "id" in item}
        dropped = [line_id for line_id in own if line_id not in kept_ids]
        for line_id in dropped:
            state.hard_delete("expenses", line_id)
        added: list[str] = []
        for item in sent:
            attributes = _line_attributes(item, types)
            if "id" in item:
                line = own[str(item["id"])]
                kept = {
                    k: line["attributes"][k]
                    for k in ("file", "category", "row")
                    if k in line["attributes"]
                }
                line["attributes"] = {**attributes, **kept, "expensesReport": head}
            else:
                highest = max((int(x["id"]) for x in state.dataset["expenses"]), default=0)
                state.expense_line_high = max(highest, state.expense_line_high) + 1
                new_id = str(state.expense_line_high)
                state.dataset["expenses"].append(
                    {
                        "id": new_id,
                        "type": "expense",
                        "attributes": {**attributes, "category": "actual", "expensesReport": head},
                    }
                )
                added.append(new_id)
        state.invalidate_caches()
        _journal(
            "update_expenses_report",
            path,
            {},
            body,
            {"collection": "expenses-reports", "id": item_id, "added": added, "dropped": dropped},
        )
        return JSONResponse(envelope_detail(expenses_report(item_id) or {}))

    @api.get(
        "/resources/{item_id}/expenses-reports",
        name="resource_expenses_reports",
        response_model=ListEnvelope[ResourceExpensesReport],
        responses=ERROR_RESPONSES,
        summary="A person's expenses reports, newest month first",
    )
    def resource_expenses_reports(request: Request, item_id: str) -> JSONResponse:
        if (blocked := gate(request, "/api/resources/expenses-reports")) is not None:
            return blocked
        if _find("resources", item_id) is None:
            return error(404, request=request)
        rows: list[dict[str, Any]] = []
        for report_id, head in _report_heads().items():
            if (head.get("resource") or {}).get("id") != item_id:
                continue
            report = expenses_report(report_id) or {}
            attributes = {k: v for k, v in report["attributes"].items() if k != "actualExpenses"}
            rows.append({"id": report_id, "type": "expensesreport", "attributes": attributes})
        rows.sort(key=lambda r: (r["attributes"]["term"], int(r["id"])), reverse=True)
        page = paginate(rows, dict(request.query_params))
        if page is None:
            return error(422, request=request)
        return JSONResponse(envelope(page[0], len(rows)))

    @api.get(
        "/agencies/{item_id}/activity-expenses",
        name="agency_activity_expenses",
        response_model=ItemEnvelope[AgencyActivityExpenses],
        responses=ERROR_RESPONSES,
        summary="An agency's activity and expenses settings: its expense types",
    )
    def agency_activity_expenses(request: Request, item_id: str) -> JSONResponse:
        if (blocked := gate(request, "/api/agencies/activity-expenses")) is not None:
            return blocked
        if _find("agencies", item_id) is None:
            return error(404, request=request)
        types = [
            {
                "reference": reference, "name": name, "taxRate": rate, "state": active,
                "ocrcategory": None, "mealDeduction": reference == 1, "guest": reference == 1,
                "position": position, "canDelete": False,
            }
            for position, (reference, name, rate, active) in enumerate(EXPENSE_TYPES)
        ]  # fmt: skip
        mileage = [{"reference": 3, "name": "Barème 5 CV", "amount": 0.548}]
        item = {
            "id": item_id,
            "type": "agency",
            "attributes": {"expenseTypes": types, "ratePerKilometerTypes": mileage},
        }
        return JSONResponse(envelope_detail(item))
