#!/usr/bin/env python3
"""Probe FILTERS — linked-entity references and state filters — on the mock or the real API.

`probe_behaviours.py` measured pagination, sorting and the incremental window.
This one asks how a consumer narrows a list WITHOUT walking it:

  1. unknown parameters: is `companyId` / `projectId` / `orderId` ignored?
  2. references     : does `keywords=CSOC<id>` / `PRJ<id>` / `BDC<id>` /
                      `FACT<id>` select the rows linked to that record, on
                      /invoices, /orders and /projects? Two references at once?
                      A reference to a record that does not exist?
  3. states         : `states[]=<n>` (bracket notation) against `states=<n>`
                      (plain), alone and combined with a reference.

The records are picked from the first rows of the tenant itself (an invoice,
its order, the order's project, the project's company). The output holds
counts and booleans only — never an identifier nor a business value — so it
can be committed.

    real : export BOOND_REAL_USER_TOKEN=… BOOND_REAL_CLIENT_TOKEN=… BOOND_REAL_CLIENT_KEY=…
           python scripts/probe_filters.py --target real --output filters.json
    mock : uv run python scripts/probe_filters.py --target mock
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from probe_behaviours import Target, total

PAGE = 500  # the general maximum: one call reads the whole narrowed list


def _rel(item: dict[str, Any], name: str) -> str | None:
    data = ((item.get("relationships") or {}).get(name) or {}).get("data") or {}
    return str(data["id"]) if data.get("id") is not None else None


def _rows(body: dict[str, Any]) -> list[dict[str, Any]]:
    return list(body.get("data") or [])


def _measure(t: Target, path: str, params: dict[str, Any], check: Any = None) -> dict[str, Any]:
    status, body = t.get(path, maxResults=PAGE, **params)
    rows = _rows(body)
    out: dict[str, Any] = {"status": status, "total": total(body), "rows": len(rows)}
    if check is not None and rows:
        out["every row matches"] = all(check(r) for r in rows)
    return out


def probe(t: Target) -> dict[str, Any]:
    out: dict[str, Any] = {"target": t.name}

    # The records: the first invoice that has an order, its order, project, company.
    _, invoices = t.get("invoices", maxResults=30)
    invoice = next((i for i in _rows(invoices) if _rel(i, "order")), None)
    if invoice is None:
        sys.exit("no invoice with an order in the first page")
    inv, order = str(invoice["id"]), _rel(invoice, "order")
    _, order_body = t.get(f"orders/{order}")
    project = _rel(order_body.get("data") or {}, "project")
    _, project_body = t.get(f"projects/{project}")
    company = _rel(project_body.get("data") or {}, "company")
    if not (project and company):
        sys.exit("the order has no project, or the project no company")
    out["records found"] = True

    base = {
        path: total(t.get(path, maxResults=1)[1]) for path in ("invoices", "orders", "projects")
    }
    out["baseline totals"] = base

    out["unknown parameters"] = {
        "invoices?companyId": _measure(t, "invoices", {"companyId": company}),
        "invoices?orderId": _measure(t, "invoices", {"orderId": order}),
        "orders?projectId": _measure(t, "orders", {"projectId": project}),
        "projects?companyId": _measure(t, "projects", {"companyId": company}),
    }

    def of_order(r: dict[str, Any]) -> bool:
        return _rel(r, "order") == order

    def of_project(r: dict[str, Any]) -> bool:
        return _rel(r, "project") == project

    def of_company(r: dict[str, Any]) -> bool:
        return _rel(r, "company") == company

    def is_(record: str) -> Any:
        return lambda r: str(r["id"]) == record

    out["references"] = {
        "invoices CSOC": _measure(t, "invoices", {"keywords": f"CSOC{company}"}),
        "invoices PRJ": _measure(t, "invoices", {"keywords": f"PRJ{project}"}),
        "invoices BDC": _measure(t, "invoices", {"keywords": f"BDC{order}"}, of_order),
        "invoices FACT": _measure(t, "invoices", {"keywords": f"FACT{inv}"}, is_(inv)),
        "invoices CSOC+PRJ": _measure(t, "invoices", {"keywords": f"CSOC{company} PRJ{project}"}),
        "invoices BDC of a missing order": _measure(t, "invoices", {"keywords": "BDC999999999"}),
        "orders CSOC": _measure(t, "orders", {"keywords": f"CSOC{company}"}),
        "orders PRJ": _measure(t, "orders", {"keywords": f"PRJ{project}"}, of_project),
        "orders BDC": _measure(t, "orders", {"keywords": f"BDC{order}"}, is_(order)),
        "projects CSOC": _measure(t, "projects", {"keywords": f"CSOC{company}"}, of_company),
        "projects PRJ": _measure(t, "projects", {"keywords": f"PRJ{project}"}, is_(project)),
    }  # fmt: skip

    def in_state(n: int) -> Any:
        return lambda r: str((r.get("attributes") or {}).get("state")) == str(n)

    states: dict[str, Any] = {}
    for n in (0, 1, 2, 3):
        states[f"invoices states[]={n}"] = _measure(t, "invoices", {"states[]": n}, in_state(n))
    states["invoices states=0"] = _measure(t, "invoices", {"states": 0}, in_state(0))
    states["invoices BDC + states[]=0"] = _measure(
        t,
        "invoices",
        {"keywords": f"BDC{order}", "states[]": 0},
        lambda r: of_order(r) and in_state(0)(r),
    )
    for n in (0, 1, 2, 3):
        states[f"orders states[]={n}"] = _measure(t, "orders", {"states[]": n}, in_state(n))
    out["states"] = states
    out["calls"] = t.calls
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--target", choices=["mock", "real"], required=True)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    result = probe(Target(args.target))
    text = json.dumps(result, indent=1, ensure_ascii=False)
    if args.output:
        args.output.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
