"""Purchases ("achats") and their payments, writable; documents attached to them.

Routes (vendor paths under `/api`, the same authentication and injected
failures as every other route, every accepted write in `GET /__admin/writes`):

  POST   /api/purchases                    create a purchase           create_purchase
  GET    /api/purchases/{id}/information   its information tab
  PUT    /api/purchases/{id}/information   merge attributes/relations  update_purchase
  GET    /api/purchases/{id}/payments      its payments, search-like rows
  GET    /api/payments/{id}                (app.py) the payment detail
  POST   /api/payments                     create a payment            create_payment
  PUT    /api/payments/{id}                merge attributes            update_payment
  DELETE /api/payments/{id}                delete it                   delete_payment
  POST   /api/documents                    multipart upload            create_document
  GET    /api/documents/{id}               download the stored bytes
  DELETE /api/documents/{id}               delete it                   delete_document

What a real tenant shows (read-only, 2026-12-21, values anonymised): a company
card's monthly spending is ONE purchase a year, `typeOf` 41, `subscription` 1
(monthly), `state` 1, its `startDate`/`endDate` covering the year, `quantity`
the number of months, `amountExcludingTax` the monthly forecast. At creation
the vendor generates ONE payment per month, each `state` 3 (scheduled), at the
forecast amounts, `number` "", no file. The payment detail carries `date`,
`startDate`, `endDate` (the month), `state`, `paymentMethod` (3 = card),
`taxRate`, `taxRates`, `number`, `expectedDate`, `forceExpectedDate`,
`performedDate`, both amounts and `informationComments`; relationships
`purchase`, `files` (`{id: "<n>_proof", type: "document"}`) and
`providerInvoice`. `/payments/{id}/information` is a 404 there, and here.

What no tenant was written to, and so is the mock's assumption
(docs/UNVERIFIED-FIELDS.md, section 9): every validation and error code below,
the statuses (200 with the record, like `DELETE /invoices`), that a `PUT`
merges what it is sent and ignores unknown keys, that a purchase's payments are
generated at creation only, that `engagedPaymentsAmountExcludingTax` is the sum
of its payments whatever their state, the payments tab's row shape, and the
whole `/documents` surface (form fields, answer, download, deletion).

Search rows (`GET /purchases`, `GET /payments`) keep the shapes they had: the
detail-only fields are stored on the record and projected out of the rows
(`purchase_row`, `payment_row`), so a consumer reading a list does not start
relying on a field the vendor serves only on a detail.
"""

from __future__ import annotations

import calendar
from collections.abc import Callable
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from .envelope import envelope, envelope_detail, paginate
from .errors import error
from .included import build_included
from .models import (
    ERROR_RESPONSES,
    Document,
    ItemEnvelope,
    ListEnvelope,
    PaymentProfile,
    PurchaseInformation,
    PurchasePaymentRow,
)
from .settings import settings
from .state import state
from .writes import DATE, _body, _find, _journal, _now, _validator_error

Gate = Callable[[Request, str], JSONResponse | None]

#: Attributes a purchase carries on its information tab and not in the search.
PURCHASE_INFO_ONLY = ("startDate", "endDate", "paymentMethod", "informationComments")
#: Attributes and relationships a payment carries on its detail and not in the search.
PAYMENT_DETAIL_ONLY = (
    "startDate", "endDate", "paymentMethod", "taxRate", "taxRates", "forceExpectedDate",
    "informationComments",
)  # fmt: skip
PAYMENT_DETAIL_RELATIONS = ("files", "providerInvoice")
#: The attributes of a row of the payments tab (`GET /purchases/{id}/payments`).
PAYMENT_TAB_FIELDS = (
    "date", "startDate", "endDate", "expectedDate", "performedDate", "state", "number",
    "amountExcludingTax", "amountIncludingTax", "numberOfFiles",
)  # fmt: skip
#: A purchase's relationship → the collection its record must exist in.
PURCHASE_RELATIONS = {
    "company": "companies",
    "contact": "contacts",
    "mainManager": "resources",
    "agency": "agencies",
    "project": "projects",
    "delivery": "deliveries",
    "pole": "poles",
}
#: What a purchase write may set (anything else is ignored).
PURCHASE_WRITABLE = (
    "title", "typeOf", "subscription", "state", "date", "startDate", "endDate", "quantity",
    "amountExcludingTax", "taxRate", "paymentMethod", "informationComments", "currency",
    "exchangeRate", "currencyAgency", "exchangeRateAgency",
)  # fmt: skip
#: What a payment write may set (anything else, `numberOfFiles` included, is ignored).
PAYMENT_WRITABLE = (
    "date", "startDate", "endDate", "expectedDate", "performedDate", "forceExpectedDate",
    "state", "number", "paymentMethod", "taxRate", "taxRates", "amountExcludingTax",
    "amountIncludingTax", "informationComments",
)  # fmt: skip
_DATES = ("date", "startDate", "endDate", "expectedDate")
_NUMBERS = ("amountExcludingTax", "amountIncludingTax", "taxRate", "quantity", "exchangeRate",
            "exchangeRateAgency")  # fmt: skip
_INTEGERS = ("typeOf", "subscription", "state", "paymentMethod", "currency", "currencyAgency")
_TEXTS = ("title", "number", "informationComments")
DOCUMENT_PARENTS = {"payment": "payments", "purchase": "purchases"}
SUBSCRIPTION_MONTHLY = 1
PAYMENT_SCHEDULED = 3
PAYMENT_FORECAST = 0
DEFAULT_PAYMENT_METHOD = 1
DEFAULT_TAX_RATE = 20.0


# ── Projections ──────────────────────────────────────────────────────────────


def purchase_row(item: dict[str, Any]) -> dict[str, Any]:
    """A purchase as the search (`GET /purchases`, `/purchases/{id}`) renders it."""
    attrs = {k: v for k, v in item["attributes"].items() if k not in PURCHASE_INFO_ONLY}
    out = {**item, "attributes": attrs}
    if "relationships" in item:
        out["relationships"] = {k: v for k, v in item["relationships"].items() if k != "files"}
    return out


def payment_row(item: dict[str, Any]) -> dict[str, Any]:
    """A payment as the search (`GET /payments`) renders it."""
    attrs = {k: v for k, v in item["attributes"].items() if k not in PAYMENT_DETAIL_ONLY}
    rels = {
        k: v
        for k, v in (item.get("relationships") or {}).items()
        if k not in PAYMENT_DETAIL_RELATIONS
    }
    return {**item, "attributes": attrs, "relationships": rels}


def _month_of(day: str) -> tuple[str, str]:
    parsed = date.fromisoformat(day)
    last = calendar.monthrange(parsed.year, parsed.month)[1]
    return parsed.replace(day=1).isoformat(), parsed.replace(day=last).isoformat()


def payment_detail(item: dict[str, Any]) -> dict[str, Any]:
    """`GET /payments/{id}`: the search attributes, then the detail's own, filled in."""
    attrs = dict(item["attributes"])
    rels = item.get("relationships") or {}
    tax_rate = attrs.get("taxRate", DEFAULT_TAX_RATE)
    if attrs.get("date") and DATE.match(str(attrs["date"])):
        first, last = _month_of(attrs["date"])
    else:
        first, last = "", ""
    defaults: dict[str, Any] = {
        "startDate": first,
        "endDate": last,
        "paymentMethod": DEFAULT_PAYMENT_METHOD,
        "taxRate": tax_rate,
        "taxRates": [tax_rate],
        "forceExpectedDate": False,
        "informationComments": "",
    }
    for key, value in defaults.items():
        attrs.setdefault(key, value)
    files = rels.get("files") or {"data": []}
    return {
        "id": item["id"],
        "type": "payment",
        "attributes": attrs,
        "relationships": {
            "purchase": rels.get("purchase", {"data": None}),
            "files": {"data": list(files.get("data") or [])},
            "providerInvoice": rels.get("providerInvoice", {"data": None}),
        },
    }


def purchase_information(item: dict[str, Any]) -> dict[str, Any]:
    """`GET /purchases/{id}/information`: the search attributes and the period."""
    attrs = dict(item["attributes"])
    attrs.setdefault("startDate", attrs.get("date", ""))
    attrs.setdefault("endDate", "")
    attrs.setdefault("paymentMethod", DEFAULT_PAYMENT_METHOD)
    attrs.setdefault("informationComments", "")
    rels = item.get("relationships") or {}
    relationships = {name: rels.get(name, {"data": None}) for name in PURCHASE_RELATIONS}
    relationships["files"] = {"data": list((rels.get("files") or {}).get("data") or [])}
    return {
        "id": item["id"],
        "type": "purchase",
        "attributes": attrs,
        "relationships": relationships,
    }


def _tab_row(item: dict[str, Any]) -> dict[str, Any]:
    detail = payment_detail(item)["attributes"]
    return {
        "id": item["id"],
        "type": "payment",
        "attributes": {key: detail.get(key) for key in PAYMENT_TAB_FIELDS},
    }


# ── Validation ───────────────────────────────────────────────────────────────


def _declared(family: str, entity: str | None = None) -> set[int]:
    setting = state.dataset.get("dictionary") or {}
    entries = setting.get(family, {})
    if entity is not None:
        entries = entries.get(entity, []) if isinstance(entries, dict) else []
    return {int(entry["id"]) for entry in entries}


def _wrong(param: str) -> JSONResponse:
    return _validator_error(param, "Wrong or missing attribute")


def _check_attributes(attrs: Any, allowed: tuple[str, ...]) -> JSONResponse | None:  # noqa: PLR0911 — one refusal per rule
    """Refuse an attribute of the wrong type before anything changes."""
    if not isinstance(attrs, dict):
        return _wrong("attributes")
    for key in allowed:
        if key not in attrs:
            continue
        value = attrs[key]
        if key in _DATES and not (isinstance(value, str) and DATE.match(value)):
            return _wrong(key)
        if key == "performedDate" and not (
            value == "" or (isinstance(value, str) and DATE.match(value))
        ):
            return _wrong(key)
        if key in _NUMBERS and (isinstance(value, bool) or not isinstance(value, int | float)):
            return _wrong(key)
        if key in _INTEGERS and (isinstance(value, bool) or not isinstance(value, int)):
            return _wrong(key)
        if key in _TEXTS and not isinstance(value, str):
            return _wrong(key)
        if key == "forceExpectedDate" and not isinstance(value, bool):
            return _wrong(key)
        if key == "taxRates" and not (
            isinstance(value, list)
            and all(isinstance(v, int | float) and not isinstance(v, bool) for v in value)
        ):
            return _wrong(key)
    if "paymentMethod" in attrs and attrs["paymentMethod"] not in _declared("paymentMethod"):
        return _wrong("paymentMethod")
    start, end = attrs.get("startDate"), attrs.get("endDate")
    if start and end and end < start:
        return _wrong("endDate")
    return None


def _check_relations(relationships: Any) -> tuple[dict[str, Any], JSONResponse | None]:
    """The purchase's relationships, each naming an existing record (or `data: null`)."""
    if relationships is None:
        return {}, None
    if not isinstance(relationships, dict):
        return {}, _wrong("relationships")
    kept: dict[str, Any] = {}
    for name, collection in PURCHASE_RELATIONS.items():
        if name not in relationships:
            continue
        relation = relationships[name]
        if not isinstance(relation, dict) or "data" not in relation:
            return {}, _wrong(name)
        data = relation["data"]
        if data is None:
            kept[name] = {"data": None}
            continue
        if not isinstance(data, dict) or _find(collection, str(data.get("id", ""))) is None:
            return {}, _wrong(name)
        record = _find(collection, str(data["id"]))
        assert record is not None
        kept[name] = {"data": {"id": record["id"], "type": record["type"]}}
    return kept, None


def _months(start: str, end: str) -> list[tuple[str, str]]:
    """(first day, last day) of every calendar month of [start, end]."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    year, month = first.year, first.month
    out: list[tuple[str, str]] = []
    while (year, month) <= (last.year, last.month):
        days = calendar.monthrange(year, month)[1]
        out.append((date(year, month, 1).isoformat(), date(year, month, days).isoformat()))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _purchase_id(payment: dict[str, Any]) -> str | None:
    data = ((payment.get("relationships") or {}).get("purchase") or {}).get("data") or {}
    return str(data["id"]) if data.get("id") is not None else None


def _payments_of(purchase_id: str) -> list[dict[str, Any]]:
    return [p for p in state.dataset.get("payments", []) if _purchase_id(p) == purchase_id]


def _recompute(purchase: dict[str, Any]) -> None:
    """Totals of a purchase: quantity times forecast, and what its payments engage."""
    attrs = purchase["attributes"]
    total = round(
        float(attrs.get("amountExcludingTax") or 0) * float(attrs.get("quantity") or 0), 2
    )
    engaged = round(
        sum(
            float(p["attributes"].get("amountExcludingTax") or 0)
            for p in _payments_of(purchase["id"])
        ),
        2,
    )
    attrs["totalAmountExcludingTax"] = total
    attrs["engagedPaymentsAmountExcludingTax"] = engaged
    attrs["deltaExcludingTax"] = round(total - engaged, 2)


def _purchase_of(payment: dict[str, Any]) -> dict[str, Any] | None:
    return _find("purchases", _purchase_id(payment) or "")


def _next_payment_id() -> str:
    highest = max((int(p["id"]) for p in state.dataset.get("payments", [])), default=0)
    state.payment_high = max(highest, state.payment_high) + 1
    return str(state.payment_high)


def _new_payment(purchase: dict[str, Any], attrs_in: dict[str, Any]) -> dict[str, Any]:
    """A payment of `purchase`: what was sent, the rest from the purchase."""
    p_attrs = purchase["attributes"]
    tax_rate = float(attrs_in.get("taxRate", p_attrs.get("taxRate", DEFAULT_TAX_RATE)))
    day = attrs_in.get("date") or attrs_in.get("startDate") or date.today().isoformat()
    first, last = _month_of(day)
    amount = float(attrs_in.get("amountExcludingTax", 0.0))
    now = _now()
    attributes: dict[str, Any] = {
        "date": day,
        "startDate": attrs_in.get("startDate", first),
        "endDate": attrs_in.get("endDate", last),
        "expectedDate": attrs_in.get("expectedDate", day),
        "forceExpectedDate": attrs_in.get("forceExpectedDate", False),
        "performedDate": attrs_in.get("performedDate", ""),
        "state": attrs_in.get("state", PAYMENT_FORECAST),
        "number": attrs_in.get("number", ""),
        "paymentMethod": attrs_in.get(
            "paymentMethod", p_attrs.get("paymentMethod", DEFAULT_PAYMENT_METHOD)
        ),
        "taxRate": tax_rate,
        "taxRates": attrs_in.get("taxRates", [tax_rate]),
        "amountExcludingTax": amount,
        "amountIncludingTax": attrs_in.get(
            "amountIncludingTax", round(amount * (1 + tax_rate / 100), 2)
        ),
        "informationComments": attrs_in.get("informationComments", ""),
        "numberOfFiles": 0,
        "canWritePayment": True,
        "creationDate": now,
        "updateDate": now,
    }
    return {
        "id": _next_payment_id(),
        "type": "payment",
        "attributes": attributes,
        "relationships": {
            "purchase": {"data": {"id": purchase["id"], "type": "purchase"}},
            "files": {"data": []},
            "providerInvoice": {"data": None},
        },
    }


def _new_purchase(attrs_in: dict[str, Any], relations: dict[str, Any]) -> dict[str, Any]:
    ids = [int(p["id"]) for p in state.dataset.get("purchases", [])]
    new_id = str(max(ids, default=0) + 1)
    now = _now()
    day = attrs_in.get("date") or date.today().isoformat()
    attributes: dict[str, Any] = {
        "date": day,
        "title": attrs_in["title"],
        "subscription": attrs_in.get("subscription", 0),
        "typeOf": attrs_in.get("typeOf", 0),
        "reference": f"ACH-{now[:4]}-{int(new_id):03d}",
        "state": attrs_in.get("state", 1),
        "taxRate": float(attrs_in.get("taxRate", DEFAULT_TAX_RATE)),
        "currency": attrs_in.get("currency", 0),
        "exchangeRate": attrs_in.get("exchangeRate", 1.0),
        "currencyAgency": attrs_in.get("currencyAgency", 0),
        "exchangeRateAgency": attrs_in.get("exchangeRateAgency", 1.0),
        "amountExcludingTax": float(attrs_in.get("amountExcludingTax", 0.0)),
        "quantity": attrs_in.get("quantity"),
        "totalAmountExcludingTax": 0.0,
        "deltaExcludingTax": 0.0,
        "engagedPaymentsAmountExcludingTax": 0.0,
        "creationDate": now,
        "updateDate": now,
        "startDate": attrs_in.get("startDate", day),
        "endDate": attrs_in.get("endDate", ""),
        "paymentMethod": attrs_in.get("paymentMethod", DEFAULT_PAYMENT_METHOD),
        "informationComments": attrs_in.get("informationComments", ""),
    }
    relationships = {name: relations.get(name, {"data": None}) for name in PURCHASE_RELATIONS}
    relationships["files"] = {"data": []}
    return {
        "id": new_id,
        "type": "purchase",
        "attributes": attributes,
        "relationships": relationships,
    }


def _schedule(purchase: dict[str, Any]) -> list[dict[str, Any]]:
    """One scheduled payment (state 3) per calendar month of a monthly purchase."""
    attrs = purchase["attributes"]
    if attrs.get("subscription") != SUBSCRIPTION_MONTHLY:
        return []
    if not (attrs.get("startDate") and attrs.get("endDate")):
        return []
    tax_rate = float(attrs["taxRate"])
    amount = float(attrs["amountExcludingTax"])
    created: list[dict[str, Any]] = []
    for first, last in _months(attrs["startDate"], attrs["endDate"]):
        payment = _new_payment(
            purchase,
            {
                "date": first,
                "startDate": first,
                "endDate": last,
                "expectedDate": first,
                "state": PAYMENT_SCHEDULED,
                "amountExcludingTax": amount,
                "amountIncludingTax": round(amount * (1 + tax_rate / 100), 2),
                "taxRate": tax_rate,
                "taxRates": [tax_rate],
                "paymentMethod": attrs["paymentMethod"],
            },
        )
        state.dataset["payments"].append(payment)
        created.append(payment)
    return created


def _purchase_envelope(purchase: dict[str, Any]) -> JSONResponse:
    detail = purchase_information(purchase)
    included = build_included([detail], state.dataset, "purchases", state.entity_index())
    return JSONResponse(envelope_detail(detail, included))


def _payment_envelope(payment: dict[str, Any]) -> JSONResponse:
    detail = payment_detail(payment)
    included = build_included([detail], state.dataset, "payments", state.entity_index())
    return JSONResponse(envelope_detail(detail, included))


def _touch(item: dict[str, Any]) -> None:
    item["attributes"]["updateDate"] = _now()


# ── Documents ────────────────────────────────────────────────────────────────


def _document_view(document: dict[str, Any]) -> dict[str, Any]:
    return {"id": document["id"], "type": "document", "attributes": dict(document["attributes"])}


def _attach(parent: dict[str, Any], document_id: str) -> None:
    rels = parent.setdefault("relationships", {})
    files = rels.get("files") or {"data": []}
    files["data"] = [*list(files.get("data") or []), {"id": document_id, "type": "document"}]
    rels["files"] = files
    if parent["type"] == "payment":
        parent["attributes"]["numberOfFiles"] = len(files["data"])
    _touch(parent)


def _detach(document: dict[str, Any]) -> None:
    attrs = document["attributes"]
    parent = _find(DOCUMENT_PARENTS[attrs["parentType"]], attrs["parentId"])
    if parent is None:
        return
    files = (parent.get("relationships") or {}).get("files") or {"data": []}
    files["data"] = [ref for ref in files.get("data") or [] if ref["id"] != document["id"]]
    if parent["type"] == "payment":
        parent["attributes"]["numberOfFiles"] = len(files["data"])
    _touch(parent)


def _drop_documents_of(parent_type: str, parent_id: str) -> list[str]:
    gone = [
        doc_id
        for doc_id, doc in state.documents.items()
        if (doc["attributes"]["parentType"], doc["attributes"]["parentId"])
        == (parent_type, parent_id)
    ]
    for doc_id in gone:
        del state.documents[doc_id]
    return gone


async def _form(request: Request) -> dict[str, Any] | JSONResponse:
    """The multipart fields: text values as `str`, the file part as bytes + metadata."""
    try:
        form = await request.form()
    except StarletteHTTPException:
        return _wrong("file")
    fields: dict[str, Any] = {}
    for key, value in form.multi_items():
        if isinstance(value, UploadFile):
            fields[key] = {
                "filename": value.filename or "",
                "content_type": value.content_type or "application/octet-stream",
                "content": await value.read(),
            }
        else:
            fields.setdefault(key, value)
    return fields


# ── Routes ───────────────────────────────────────────────────────────────────


def register(api: APIRouter, gate: Gate) -> None:
    """Attach the purchase, payment and document routes to the `/api` router."""
    _register_purchases(api, gate)
    _register_payments(api, gate)
    _register_documents(api, gate)


def _forbidden(request: Request, collection: str) -> JSONResponse | None:
    if collection in settings.forbidden_collections:
        return error(403, request=request)
    return None


def _register_purchases(api: APIRouter, gate: Gate) -> None:  # noqa: PLR0915 — closures on `gate`
    @api.post(
        "/purchases",
        name="create_purchase",
        response_model=ItemEnvelope[PurchaseInformation],
        responses=ERROR_RESPONSES,
        summary="Create a purchase (a monthly one gets one scheduled payment per month)",
    )
    async def create_purchase(request: Request) -> JSONResponse:
        if (blocked := gate(request, "/api/purchases")) is not None:
            return blocked
        if (refused := _forbidden(request, "purchases")) is not None:
            return refused
        body = await _body(request)
        data = body.get("data") or {}
        attrs_in = data.get("attributes") or {}
        if not isinstance(attrs_in, dict) or not str(attrs_in.get("title") or "").strip():
            return _validator_error("title")
        if (refused := _check_attributes(attrs_in, PURCHASE_WRITABLE)) is not None:
            return refused
        relations, refused = _check_relations(data.get("relationships"))
        if refused is not None:
            return refused
        purchase = _new_purchase(attrs_in, relations)
        state.dataset["purchases"].append(purchase)
        payments = _schedule(purchase)
        if purchase["attributes"]["quantity"] is None:
            purchase["attributes"]["quantity"] = float(len(payments) or 1)
        _recompute(purchase)
        state.invalidate_caches()
        _journal(
            "create_purchase",
            "/api/purchases",
            {},
            body,
            {
                "collection": "purchases",
                "id": purchase["id"],
                "payments": [p["id"] for p in payments],
            },
        )
        return _purchase_envelope(purchase)

    @api.get(
        "/purchases/{item_id}/information",
        name="get_purchase_information",
        response_model=ItemEnvelope[PurchaseInformation],
        responses=ERROR_RESPONSES,
        summary="Information tab: purchase",
    )
    def get_purchase_information(request: Request, item_id: str) -> JSONResponse:
        if (blocked := gate(request, "/api/purchases/information")) is not None:
            return blocked
        if (refused := _forbidden(request, "purchases")) is not None:
            return refused
        purchase = _find("purchases", item_id)
        if purchase is None:
            return error(404, request=request)
        return _purchase_envelope(purchase)

    @api.put(
        "/purchases/{item_id}/information",
        name="update_purchase_information",
        response_model=ItemEnvelope[PurchaseInformation],
        responses=ERROR_RESPONSES,
        summary="Update a purchase (attributes merged; payments are not regenerated)",
    )
    async def update_purchase(request: Request, item_id: str) -> JSONResponse:  # noqa: PLR0911
        path = f"/api/purchases/{item_id}/information"
        if (blocked := gate(request, "/api/purchases/information")) is not None:
            return blocked
        if (refused := _forbidden(request, "purchases")) is not None:
            return refused
        purchase = _find("purchases", item_id)
        if purchase is None:
            return error(404, request=request)
        body = await _body(request)
        data = body.get("data") or {}
        attrs_in = data.get("attributes") or {}
        if (refused := _check_attributes(attrs_in, PURCHASE_WRITABLE)) is not None:
            return refused
        if "title" in attrs_in and not str(attrs_in["title"]).strip():
            return _validator_error("title")
        relations, refused = _check_relations(data.get("relationships"))
        if refused is not None:
            return refused
        changed = [k for k in PURCHASE_WRITABLE if k in attrs_in]
        for key in changed:
            purchase["attributes"][key] = attrs_in[key]
        purchase.setdefault("relationships", {}).update(relations)
        _recompute(purchase)
        _touch(purchase)
        state.invalidate_caches()
        _journal(
            "update_purchase",
            path,
            {},
            body,
            {"collection": "purchases", "id": item_id, "attributes": changed,
             "relationships": sorted(relations)},
        )  # fmt: skip
        return _purchase_envelope(purchase)

    @api.get(
        "/purchases/{item_id}/payments",
        name="purchase_payments",
        response_model=ListEnvelope[PurchasePaymentRow],
        responses=ERROR_RESPONSES,
        summary="A purchase's payments (search-like rows: no comments, no files)",
    )
    def purchase_payments(request: Request, item_id: str) -> JSONResponse:
        if (blocked := gate(request, "/api/purchases/payments")) is not None:
            return blocked
        if (refused := _forbidden(request, "purchases")) is not None:
            return refused
        if _find("purchases", item_id) is None:
            return error(404, request=request)
        rows = [_tab_row(p) for p in _payments_of(item_id)]
        rows.sort(key=lambda r: (r["attributes"]["date"] or "", int(r["id"])))
        page = paginate(rows, dict(request.query_params))
        if page is None:
            return error(422, "Wrong or missing attribute: page/maxResults")
        return JSONResponse(envelope(page[0], len(rows)))


def _register_payments(api: APIRouter, gate: Gate) -> None:
    @api.post(
        "/payments",
        name="create_payment",
        response_model=ItemEnvelope[PaymentProfile],
        responses=ERROR_RESPONSES,
        summary="Create a payment on a purchase",
    )
    async def create_payment(request: Request) -> JSONResponse:
        if (blocked := gate(request, "/api/payments")) is not None:
            return blocked
        if (refused := _forbidden(request, "payments")) is not None:
            return refused
        body = await _body(request)
        data = body.get("data") or {}
        ref = ((data.get("relationships") or {}).get("purchase") or {}).get("data")
        if not isinstance(ref, dict) or not ref.get("id"):
            return _validator_error("purchase")
        purchase = _find("purchases", str(ref["id"]))
        if purchase is None:
            return _wrong("purchase")
        attrs_in = data.get("attributes") or {}
        if (refused := _check_payment(attrs_in)) is not None:
            return refused
        payment = _new_payment(
            purchase, {k: attrs_in[k] for k in PAYMENT_WRITABLE if k in attrs_in}
        )
        state.dataset["payments"].append(payment)
        _recompute(purchase)
        state.invalidate_caches()
        _journal(
            "create_payment",
            "/api/payments",
            {},
            body,
            {"collection": "payments", "id": payment["id"], "purchase": purchase["id"]},
        )
        return _payment_envelope(payment)

    @api.put(
        "/payments/{item_id}",
        name="update_payment",
        response_model=ItemEnvelope[PaymentProfile],
        responses=ERROR_RESPONSES,
        summary="Update a payment (attributes merged)",
    )
    async def update_payment(request: Request, item_id: str) -> JSONResponse:
        path = f"/api/payments/{item_id}"
        if (blocked := gate(request, path)) is not None:
            return blocked
        if (refused := _forbidden(request, "payments")) is not None:
            return refused
        payment = _find("payments", item_id)
        if payment is None:
            return error(404, request=request)
        body = await _body(request)
        attrs_in = (body.get("data") or {}).get("attributes") or {}
        if (refused := _check_payment(attrs_in)) is not None:
            return refused
        # Fill the detail's fields a seeded payment may lack before merging.
        payment["attributes"] = payment_detail(payment)["attributes"]
        changed = [k for k in PAYMENT_WRITABLE if k in attrs_in]
        for key in changed:
            payment["attributes"][key] = attrs_in[key]
        _touch(payment)
        if (purchase := _purchase_of(payment)) is not None:
            _recompute(purchase)
        state.invalidate_caches()
        _journal(
            "update_payment",
            path,
            {},
            body,
            {"collection": "payments", "id": item_id, "attributes": changed},
        )
        return _payment_envelope(payment)

    @api.delete(
        "/payments/{item_id}",
        name="delete_payment",
        response_model=None,
        responses=ERROR_RESPONSES,
        summary="Delete a payment (and the documents attached to it)",
    )
    def delete_payment(request: Request, item_id: str) -> JSONResponse:
        path = f"/api/payments/{item_id}"
        if (blocked := gate(request, path)) is not None:
            return blocked
        if (refused := _forbidden(request, "payments")) is not None:
            return refused
        payment = _find("payments", item_id)
        if payment is None:
            return error(404, request=request)
        detail = payment_detail(payment)
        purchase = _purchase_of(payment)
        state.hard_delete("payments", item_id)
        documents = _drop_documents_of("payment", item_id)
        if purchase is not None:
            _recompute(purchase)
        state.invalidate_caches()
        _journal(
            "delete_payment",
            path,
            dict(request.query_params),
            None,
            {
                "collection": "payments",
                "id": item_id,
                "purchase": purchase["id"] if purchase else None,
                "documents": documents,
            },
        )
        return JSONResponse(envelope_detail(detail))


def _check_payment(attrs_in: Any) -> JSONResponse | None:
    if (refused := _check_attributes(attrs_in, PAYMENT_WRITABLE)) is not None:
        return refused
    if "state" in attrs_in and attrs_in["state"] not in _declared("state", "payment"):
        return _wrong("state")
    return None


_DOCUMENT_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["parentType", "parentId"],
                "properties": {
                    "parentType": {"type": "string", "enum": sorted(DOCUMENT_PARENTS)},
                    "parentId": {"type": "string"},
                    "file": {"type": "string", "format": "binary"},
                    "fileUrl": {"type": "string"},
                },
            }
        }
    },
}


def _register_documents(api: APIRouter, gate: Gate) -> None:
    @api.post(
        "/documents",
        name="create_document",
        response_model=ItemEnvelope[Document],
        responses=ERROR_RESPONSES,
        summary="Attach a document (multipart `file`, or a `fileUrl`) to a payment or purchase",
        openapi_extra={"requestBody": _DOCUMENT_BODY},
    )
    async def create_document(request: Request) -> JSONResponse:  # noqa: PLR0911
        if (blocked := gate(request, "/api/documents")) is not None:
            return blocked
        if (refused := _forbidden(request, "documents")) is not None:
            return refused
        fields = await _form(request)
        if isinstance(fields, JSONResponse):
            return fields
        parent_type = fields.get("parentType")
        if not isinstance(parent_type, str) or parent_type not in DOCUMENT_PARENTS:
            return _wrong("parentType")
        parent_id = fields.get("parentId")
        parent = (
            _find(DOCUMENT_PARENTS[parent_type], parent_id) if isinstance(parent_id, str) else None
        )
        if parent is None:
            return _wrong("parentId")
        upload, url = fields.get("file"), fields.get("fileUrl")
        if isinstance(upload, dict):
            content: bytes | None = upload["content"]
            name, content_type = upload["filename"], upload["content_type"]
            url = None
        elif isinstance(url, str) and url.strip():
            content, content_type = None, None
            name = url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0] or url
        else:
            return _validator_error("file")
        state.document_high += 1
        document_id = f"{state.document_high}_proof"
        attributes: dict[str, Any] = {
            "name": name,
            "parentType": parent_type,
            "parentId": parent["id"],
            "size": len(content) if content is not None else None,
            "contentType": content_type,
            "fileUrl": url,
        }
        state.documents[document_id] = {
            "id": document_id,
            "type": "document",
            "attributes": attributes,
            "content": content,
        }
        _attach(parent, document_id)
        state.invalidate_caches()
        _journal(
            "create_document",
            "/api/documents",
            {},
            {k: v for k, v in attributes.items() if k != "size"},
            {"collection": "documents", "id": document_id, "size": attributes["size"]},
        )
        return JSONResponse(envelope_detail(_document_view(state.documents[document_id])))

    @api.get(
        "/documents/{item_id}",
        name="get_document",
        response_class=Response,
        responses={
            **ERROR_RESPONSES,
            200: {
                "content": {"application/octet-stream": {}},
                "description": "The stored bytes, with their content type (ASSUMED route).",
            },
        },
        summary="Download a document's bytes",
    )
    def get_document(request: Request, item_id: str) -> Response:
        if (blocked := gate(request, f"/api/documents/{item_id}")) is not None:
            return blocked
        if (refused := _forbidden(request, "documents")) is not None:
            return refused
        document = state.documents.get(item_id)
        if document is None:
            return error(404, request=request)
        attrs = document["attributes"]
        if document["content"] is None:
            return RedirectResponse(attrs["fileUrl"], status_code=302)
        return Response(
            content=document["content"],
            media_type=attrs["contentType"],
            headers={"Content-Disposition": f'attachment; filename="{attrs["name"]}"'},
        )

    @api.delete(
        "/documents/{item_id}",
        name="delete_document",
        response_model=None,
        responses=ERROR_RESPONSES,
        summary="Delete a document, and its reference on the parent",
    )
    def delete_document(request: Request, item_id: str) -> JSONResponse:
        path = f"/api/documents/{item_id}"
        if (blocked := gate(request, path)) is not None:
            return blocked
        if (refused := _forbidden(request, "documents")) is not None:
            return refused
        document = state.documents.pop(item_id, None)
        if document is None:
            return error(404, request=request)
        _detach(document)
        state.invalidate_caches()
        _journal(
            "delete_document",
            path,
            dict(request.query_params),
            None,
            {
                "collection": "documents",
                "id": item_id,
                "parentType": document["attributes"]["parentType"],
                "parentId": document["attributes"]["parentId"],
            },
        )
        return JSONResponse(envelope_detail(_document_view(document)))


__all__ = ["payment_detail", "payment_row", "purchase_information", "purchase_row", "register"]
