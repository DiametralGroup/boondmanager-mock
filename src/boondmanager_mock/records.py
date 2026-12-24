"""Create, change and delete the ordinary records: companies, contacts, projects…

One table (`RECORDS`), one set of routes per entry, the same authentication and
injected failures as every other route, every accepted write in
`GET /__admin/writes`:

  POST   /api/{path}                    create        create_{type}
  GET    /api/{path}/{id}/information   its information tab, where there is one
  PUT    /api/{path}/{id}/information   merge         update_{type}
  PUT    /api/{path}/{id}               the same, for a record without tabs
  DELETE /api/{path}/{id}               delete it     delete_{type}

Paths, attribute names, relationships and what a creation requires are the
public OpenAPI's (https://doc.boondmanager.com/api/, read 2026-12-24).
NOTHING here was observed on a tenant: what the mock assumes of the behaviour is
listed in docs/UNVERIFIED-FIELDS.md, section 10.

An attribute the search does not serve is kept APART (`state.record_tabs`), so a
write never makes a list or a profile carry a field the vendor does not put
there.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .envelope import envelope_detail
from .errors import error
from .included import build_included
from .models import ERROR_RESPONSES, ItemEnvelope, RecordInformation
from .settings import settings
from .state import state
from .writes import DATE, _body, _find, _journal, _now, _validator_error

Gate = Callable[[Request, str], JSONResponse | None]

TEXT, INTEGER, NUMBER, BOOLEAN, DAY, MOMENT, LIST, OBJECT = (
    "text", "integer", "number", "boolean", "day", "moment", "list", "object",
)  # fmt: skip


def _kinds(**names: str) -> dict[str, str]:
    """`text="a b"` → `{"a": "text", "b": "text"}`."""
    return {name: kind for kind, listed in names.items() for name in listed.split()}


@dataclass(frozen=True)
class RecordSpec:
    """What one record type accepts, from the public OpenAPI."""

    path: str
    key: str
    type: str
    attributes: dict[str, str]
    #: relationship → the collections its record may live in
    relations: dict[str, tuple[str, ...]]
    required: tuple[str, ...] = ()
    required_relations: tuple[str, ...] = ()
    #: `PUT /{path}/{id}/information` (a record with tabs) or `PUT /{path}/{id}`
    tab: bool = True
    #: `GET …/information` is served here (companies and resources have their own handler)
    serves_tab: bool = True


_MONEY = "currency currencyAgency"
_RATES = "exchangeRate exchangeRateAgency"
_PLACE = "address postcode town country subDivision"
_OWNERS: dict[str, tuple[str, ...]] = {
    "mainManager": ("resources",),
    "agency": ("agencies",),
    "pole": ("poles",),
}
_CLIENT: dict[str, tuple[str, ...]] = {"company": ("companies",), "contact": ("contacts",)}

RECORDS: tuple[RecordSpec, ...] = (
    RecordSpec(
        "companies",
        "companies",
        "company",
        _kinds(
            text=f"name website phone1 fax {_PLACE} number expertiseArea informationComments "
            "vatNumber registrationNumber legalStatus registeredOffice apeCode",
            integer="state staff",
            moment="creationDate",
            list="departments billingDetails socialNetworks",
            object="origin",
        ),
        {**_OWNERS, "parentCompany": ("companies",)},
        required=("name",),
        serves_tab=False,
    ),
    RecordSpec(
        "contacts",
        "contacts",
        "contact",
        _kinds(
            text=f"firstName lastName email1 email2 email3 phone1 phone2 fax {_PLACE} "
            "informationComments department function",
            integer="civility state",
            moment="creationDate",
            list="activityAreas tools socialNetworks typesOf",
            object="origin",
        ),
        {**_OWNERS, "company": ("companies",)},
        required=("firstName", "lastName"),
        required_relations=("company",),
    ),
    RecordSpec(
        "opportunities",
        "opportunities",
        "opportunity",
        _kinds(
            text="title reference criteria expertiseArea place startDate",
            integer=f"state typeOf duration {_MONEY}",
            number="estimatesExcludingTax turnoverEstimatedExcludingTax weighting "
            f"workUnitRate {_RATES}",
            boolean="isVisible forceWeighting",
            day="endDate closingDate answerDate",
            moment="creationDate",
            list="activityAreas tools positioningSuggestFilters",
            object="origin stateReason",
        ),
        {**_OWNERS, **_CLIENT, "hrManager": ("resources",)},
        required=("title",),
    ),
    RecordSpec(
        "projects",
        "projects",
        "project",
        _kinds(
            text=f"reference {_PLACE} informationComments",
            integer=f"state typeOf {_MONEY}",
            number=f"workUnitRate {_RATES}",
            boolean="showBatchesMarkersTab",
            day="startDate endDate",
            moment="creationDate",
            list="deliverySuggestFilters perimetersHistory",
            object="stateReason",
        ),
        {
            **_OWNERS,
            **_CLIENT,
            "opportunity": ("opportunities",),
            "technical": ("contacts",),
            "intermediaryCompany": ("companies",),
            "intermediaryContact": ("contacts",),
        },
        required=("typeOf",),
    ),
    RecordSpec(
        "orders",
        "orders",
        "order",
        _kinds(
            text="number typeOf reference language informationComments legals",
            integer="state paymentMethod paymentTerm",
            number="turnoverOrderedExcludingTax",
            boolean="customerAgreement forceDate billingCapBlocked",
            day="date startDate endDate",
            list="billableItemTypes taxRates taxes schedules",
        ),
        {"mainManager": ("resources",), "project": ("projects",)},
        required=("number",),
        required_relations=("project",),
    ),
    RecordSpec(
        "candidates",
        "candidates",
        "candidate",
        _kinds(
            text=f"title firstName lastName email1 email2 email3 phone1 phone2 phone3 fax {_PLACE} "
            "globalEvaluation informationComments",
            integer="civility state typeOf availability",
            boolean="isVisible",
            day="dateOfBirth",
            moment="creationDate",
            list="mobilityAreas evaluations socialNetworks",
            object="source stateReason",
        ),
        {**_OWNERS, "hrManager": ("resources",)},
        required=("firstName", "lastName"),
    ),
    RecordSpec(
        "resources",
        "resources",
        "resource",
        _kinds(
            text=f"title firstName lastName email1 email2 email3 phone1 phone2 phone3 fax {_PLACE} "
            "function availability informationComments",
            integer=f"civility state typeOf {_MONEY}",
            number=f"averageDailyPriceExcludingTax {_RATES}",
            boolean="isVisible forceAvailability",
            day="dateOfBirth",
            moment="creationDate",
            list="mobilityAreas socialNetworks",
        ),
        {**_OWNERS, "hrManager": ("resources",)},
        required=("email1", "firstName", "lastName"),
        required_relations=("agency", "mainManager"),
        serves_tab=False,
    ),
    RecordSpec(
        "actions",
        "actions",
        "action",
        _kinds(
            text="title text location startTimezone endTimezone",
            integer="typeOf",
            boolean="synchronizeWithAdvancedAppCalendar",
            moment="startDate endDate",
            list="guests",
        ),
        {
            "mainManager": ("resources",),
            "company": ("companies",),
            "dependsOn": (
                "contacts",
                "companies",
                "opportunities",
                "projects",
                "orders",
                "invoices",
                "purchases",
                "candidates",
                "resources",
            ),
        },
        required=("typeOf",),
        required_relations=("dependsOn",),
        tab=False,
    ),
    RecordSpec(
        "deliveries",
        "deliveries",
        "delivery",
        _kinds(
            text="title informationComments conditions calendar",
            integer="typeOf state",
            number="averageDailyPriceExcludingTax averageDailyContractCost "
            "numberOfDaysInvoicedOrQuantity numberOfDaysFree dailyExpenses "
            "monthlyExpenses numberOfWorkingDays weeklyWorkingHours "
            "averageHourlyPriceExcludingTax subscriptionQuantityCharged subscriptionQuantityFree "
            "subscriptionPriceExcludingTax",
            boolean="forceAverageDailyPriceExcludingTax forceAverageHourlyPriceExcludingTax "
            "isTurnoverProductionIncluded",
            day="startDate endDate",
            list="additionalTurnoverAndCosts expensesDetails advantageTypes exceptionalScales",
        ),
        {
            "project": ("projects",),
            "dependsOn": ("resources", "candidates"),
            "contract": ("contracts",),
        },
        required_relations=("project", "dependsOn"),
        tab=False,
    ),
)

#: Purchases have their own module; only their deletion is missing there.
DELETE_ONLY = (RecordSpec("purchases", "purchases", "purchase", {}, {}),)

_EMPTY: dict[type, Any] = {str: "", bool: False, int: 0, float: 0.0, list: [], dict: {}}


def _of_kind(kind: str, value: Any) -> bool:
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return {
        TEXT: isinstance(value, str),
        INTEGER: isinstance(value, int) and not isinstance(value, bool),
        NUMBER: number,
        BOOLEAN: isinstance(value, bool),
        DAY: isinstance(value, str) and (value == "" or DATE.match(value) is not None),
        MOMENT: isinstance(value, str) and DATE.match(value[:10]) is not None,
        LIST: isinstance(value, list),
        OBJECT: isinstance(value, dict),
    }[kind]


def _wrong(param: str, detail: str = "Wrong or missing attribute") -> JSONResponse:
    return _validator_error(param, detail)


def _attributes(
    spec: RecordSpec, sent: Any, *, creating: bool
) -> tuple[dict[str, Any], JSONResponse | None]:
    if not isinstance(sent, dict):
        return {}, _wrong("attributes")
    for name, value in sent.items():
        if name not in spec.attributes:
            return {}, _wrong(name, "Unknown attribute")
        if not _of_kind(spec.attributes[name], value):
            return {}, _wrong(name)
    for name in spec.required:
        if (creating or name in sent) and sent.get(name) in (None, ""):
            return {}, _wrong(name, "Missing required attribute")
    return sent, None


def _relations(
    spec: RecordSpec, sent: Any, *, creating: bool
) -> tuple[dict[str, Any], JSONResponse | None]:
    """The relationships sent, each naming an existing record of an accepted type."""
    if sent is None:
        sent = {}
    if not isinstance(sent, dict):
        return {}, _wrong("relationships")
    kept: dict[str, Any] = {}
    for name, relation in sent.items():
        if name not in spec.relations or not isinstance(relation, dict) or "data" not in relation:
            return {}, _wrong(name)
        data = relation["data"]
        if data is None and name not in spec.required_relations:
            kept[name] = {"data": None}
            continue
        wanted = str((data or {}).get("id", "")) if isinstance(data, dict) else ""
        found = (_find(key, wanted) for key in spec.relations[name])
        record = next((r for r in found if r and r["type"] == (data or {}).get("type")), None)
        if record is None:
            return {}, _wrong(name)
        kept[name] = {"data": {"id": record["id"], "type": record["type"]}}
    missing = [name for name in spec.required_relations if creating and name not in kept]
    return kept, _wrong(missing[0], "Missing required attribute") if missing else None


def _store(spec: RecordSpec, item: dict[str, Any], sent: dict[str, Any]) -> None:
    """Attributes the search serves on the record, the others on its tab."""
    served = _served(spec)
    for name, value in sent.items():
        if not served or name in served:
            item["attributes"][name] = value
        else:
            state.record_tabs.setdefault((spec.type, item["id"]), {})[name] = value


def _served(spec: RecordSpec) -> set[str]:
    items = state.dataset.get(spec.key) or []
    return set(items[0]["attributes"]) if items else set()


def _next_id(spec: RecordSpec) -> str:
    highest = max((int(i["id"]) for i in state.dataset.get(spec.key, [])), default=0)
    state.record_high[spec.key] = max(highest, state.record_high.get(spec.key, 0)) + 1
    return str(state.record_high[spec.key])


def _blank(spec: RecordSpec) -> dict[str, Any]:
    """Every attribute the search serves, empty: a new record has the shape of the others."""
    model = (state.dataset.get(spec.key) or [{"attributes": {}}])[0]
    attributes = {
        name: copy.copy(_EMPTY.get(type(value))) for name, value in model["attributes"].items()
    }
    attributes.update({name: True for name in attributes if name.startswith("can")})
    now = _now()
    attributes.update({name: now for name in ("creationDate", "updateDate") if name in attributes})
    return attributes


def information(spec: RecordSpec, item: dict[str, Any]) -> dict[str, Any]:
    """The record with its tab: what the search serves, then what only the tab does."""
    tab = {
        name: copy.copy({TEXT: "", LIST: [], BOOLEAN: False}.get(kind))
        for name, kind in spec.attributes.items()
        if name not in item["attributes"]
    }
    tab.update(state.record_tabs.get((spec.type, item["id"]), {}))
    relationships = {name: {"data": None} for name in spec.relations}
    relationships.update({k: v for k, v in (item.get("relationships") or {}).items() if v})
    return {
        "id": item["id"],
        "type": spec.type,
        "attributes": {**item["attributes"], **tab},
        "relationships": relationships,
    }


def _envelope(spec: RecordSpec, item: dict[str, Any]) -> JSONResponse:
    detail = information(spec, item)
    included = build_included([detail], state.dataset, spec.key, state.entity_index())
    return JSONResponse(envelope_detail(detail, included))


def register(api: APIRouter, gate: Gate) -> None:
    """Attach the record routes to the `/api` router."""
    for spec in RECORDS:
        _register_changes(api, gate, spec)
        if spec.tab and spec.serves_tab:
            _register_tab(api, gate, spec)
    for spec in (*RECORDS, *DELETE_ONLY):
        _register_deletion(api, gate, spec)


def _blocked(gate: Gate, request: Request, spec: RecordSpec, path: str) -> JSONResponse | None:
    if (stopped := gate(request, path)) is not None:
        return stopped
    return error(403, request=request) if spec.path in settings.forbidden_collections else None


def _register_tab(api: APIRouter, gate: Gate, spec: RecordSpec) -> None:
    @api.get(
        f"/{spec.path}/{{item_id}}/information",
        name=f"get_{spec.type}_information",
        response_model=ItemEnvelope[RecordInformation],
        responses=ERROR_RESPONSES,
        summary=f"Information tab: {spec.type}",
    )
    def _get(request: Request, item_id: str) -> JSONResponse:
        if (stopped := _blocked(gate, request, spec, f"/api/{spec.path}/information")) is not None:
            return stopped
        item = _find(spec.key, item_id)
        return error(404, request=request) if item is None else _envelope(spec, item)


def _register_changes(api: APIRouter, gate: Gate, spec: RecordSpec) -> None:
    @api.post(
        f"/{spec.path}",
        name=f"create_{spec.type}",
        response_model=ItemEnvelope[RecordInformation],
        responses=ERROR_RESPONSES,
        summary=f"Create: {spec.type}",
    )
    async def _create(request: Request) -> JSONResponse:
        if (stopped := _blocked(gate, request, spec, f"/api/{spec.path}")) is not None:
            return stopped
        body = await _body(request)
        data = body.get("data") or {}
        if data.get("type") != spec.type:
            return _wrong("type")
        sent, refused = _attributes(spec, data.get("attributes") or {}, creating=True)
        if refused is not None:
            return refused
        relations, refused = _relations(spec, data.get("relationships"), creating=True)
        if refused is not None:
            return refused
        item: dict[str, Any] = {
            "id": _next_id(spec),
            "type": spec.type,
            "attributes": _blank(spec),
            "relationships": {**{name: {"data": None} for name in spec.relations}, **relations},
        }
        _store(spec, item, sent)
        state.dataset[spec.key].append(item)
        if spec.type == "company" and "parentCompany" in relations:
            _link_parent(item["id"], relations["parentCompany"]["data"])
        state.invalidate_caches()
        result = {"collection": spec.key, "id": item["id"]}
        _journal(f"create_{spec.type}", f"/api/{spec.path}", {}, body, result)
        return _envelope(spec, item)

    suffix = "/information" if spec.tab else ""

    @api.put(
        f"/{spec.path}/{{item_id}}{suffix}",
        name=f"update_{spec.type}",
        response_model=ItemEnvelope[RecordInformation],
        responses=ERROR_RESPONSES,
        summary=f"Update: {spec.type} (what is sent is merged)",
    )
    async def _update(request: Request, item_id: str) -> JSONResponse:
        if (stopped := _blocked(gate, request, spec, f"/api/{spec.path}{suffix}")) is not None:
            return stopped
        item = _find(spec.key, item_id)
        if item is None:
            return error(404, request=request)
        body = await _body(request)
        data = body.get("data") or {}
        if data.get("type") != spec.type or str(data.get("id")) != item_id:
            return _wrong("id")
        sent, refused = _attributes(spec, data.get("attributes") or {}, creating=False)
        if refused is not None:
            return refused
        relations, refused = _relations(spec, data.get("relationships"), creating=False)
        if refused is not None:
            return refused
        _store(spec, item, sent)
        item["relationships"] = {**(item.get("relationships") or {}), **relations}
        if spec.type == "company" and "parentCompany" in relations:
            _link_parent(item_id, relations["parentCompany"]["data"])
        if "updateDate" in item["attributes"]:
            item["attributes"]["updateDate"] = _now()
        state.invalidate_caches()
        result = {"collection": spec.key, "id": item_id, "changed": sorted([*sent, *relations])}
        _journal(f"update_{spec.type}", f"/api/{spec.path}/{item_id}{suffix}", {}, body, result)
        return _envelope(spec, item)


def _link_parent(company_id: str, parent: dict[str, str] | None) -> None:
    parents: dict[str, str] = state.dataset.setdefault("company_parents", {})
    if parent is None:
        parents.pop(company_id, None)
    else:
        parents[company_id] = parent["id"]


def _register_deletion(api: APIRouter, gate: Gate, spec: RecordSpec) -> None:
    @api.delete(
        f"/{spec.path}/{{item_id}}",
        name=f"delete_{spec.type}",
        response_model=ItemEnvelope[RecordInformation],
        responses=ERROR_RESPONSES,
        summary=f"Delete: {spec.type}",
    )
    def _delete(request: Request, item_id: str) -> JSONResponse:
        if (stopped := _blocked(gate, request, spec, f"/api/{spec.path}")) is not None:
            return stopped
        item = _find(spec.key, item_id)
        if item is None:
            return error(404, request=request)
        answer = _envelope(spec, item)
        state.record_high[spec.key] = max(int(item_id), state.record_high.get(spec.key, 0))
        state.record_tabs.pop((spec.type, item_id), None)
        state.hard_delete(spec.key, item_id)
        result = {"collection": spec.key, "id": item_id}
        _journal(f"delete_{spec.type}", f"/api/{spec.path}/{item_id}", {}, None, result)
        return answer
