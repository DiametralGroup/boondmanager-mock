"""How a list is narrowed WITHOUT walking it: references in `keywords`, and `states`.

Measured on a production tenant on 2026-12-18 (`scripts/probe_filters.py`,
docs/comparisons/2026-12-18.md). What the vendor does, and so what the mock does:

- **No `companyId`, `projectId`, `orderId`…** A list endpoint has no such
  parameter: it is accepted and IGNORED, and the whole table comes back. The
  mock ignores every parameter it does not know, so this needs no code; it is
  written here because it is the trap.
- **A reference in `keywords`** selects the rows linked to a record:
  `CSOC<id>` a company, `PRJ<id>` a project, `BDC<id>` an order, `FACT<id>` an
  invoice, and the other prefixes of `PREFIXES`. Measured on /invoices,
  /orders and /projects: an invoice belongs to its order, to that order's
  project and to the project's company; an order to its project and its
  company; a project to its company. Several references are ANDed. A
  reference to a record that does not exist answers no row, not the table.
  On the other collections the mock links a row to itself and to its direct
  relationships: an assumption, nobody has measured them.
- **Text that is not a reference** keeps the mock's coarse full-text match.
- **`states[]=<n>` (or `states=<n>`)** keeps the rows in those states, on
  /invoices and /orders. A code the entity's dictionary does not declare is
  IGNORED (measured: `/orders?states[]=2` answered every order). With several
  codes the mock keeps the declared ones and ignores the filter only when
  none is declared (not measured).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

#: Prefix of a reference → the JSON:API type it names.
PREFIXES = {
    "CSOC": "company",
    "PRJ": "project",
    "BDC": "order",
    "FACT": "invoice",
    "COMP": "resource",
    "CCON": "contact",
    "CAND": "candidate",
    "AO": "opportunity",
    "ACH": "purchase",
    "MIS": "delivery",
    "PROD": "product",
    "CTR": "contract",
}
_ALTERNATION = "|".join(sorted(PREFIXES, key=len, reverse=True))
_REFERENCE = re.compile(rf"^({_ALTERNATION})(\d+)$")

#: The relationships followed from a row to its parents
#: (an invoice → its order → its project → its company).
_PARENTS = ("order", "project", "company")

#: The collections whose `states` filter was measured, and the dictionary entry of their codes.
STATE_FILTERED = {"invoices": "invoice", "orders": "order"}

Ref = tuple[str, str]


def split_keywords(keywords: str) -> tuple[list[Ref], str]:
    """The references of `keywords`, and the rest of its text."""
    refs: list[Ref] = []
    words: list[str] = []
    for word in keywords.split():
        if match := _REFERENCE.match(word.upper()):
            refs.append((PREFIXES[match.group(1)], match.group(2)))
        else:
            words.append(word)
    return refs, " ".join(words)


def _related(item: dict[str, Any]) -> Iterable[tuple[str, Ref]]:
    for name, rel in (item.get("relationships") or {}).items():
        data = (rel or {}).get("data") if isinstance(rel, dict) else None
        if isinstance(data, dict) and data.get("type") and data.get("id") is not None:
            yield name, (str(data["type"]), str(data["id"]))


def links(item: dict[str, Any], index: dict[Ref, dict[str, Any]]) -> set[Ref]:
    """The records a row belongs to: itself, its direct relationships, and its parents' chain."""
    found: set[Ref] = {(str(item.get("type")), str(item.get("id")))}
    found.update(ref for _, ref in _related(item))
    seen: set[Ref] = set()
    frontier = [ref for name, ref in _related(item) if name in _PARENTS]
    while frontier:
        ref = frontier.pop()
        if ref in seen:
            continue
        seen.add(ref)
        found.add(ref)
        if (parent := index.get(ref)) is not None:
            frontier.extend(r for name, r in _related(parent) if name in _PARENTS)
    return found


def apply_keywords(
    items: list[dict[str, Any]],
    keywords: str,
    index: dict[Ref, dict[str, Any]],
    blobs: list[str] | None = None,
) -> list[dict[str, Any]]:
    """References first (each must link the row), then the coarse full-text match."""
    if not keywords or not keywords.strip():
        return items
    refs, text = split_keywords(keywords)
    if refs:
        kept = [
            (i, item)
            for i, item in enumerate(items)
            if all(ref in links(item, index) for ref in refs)
        ]
    else:
        kept = list(enumerate(items))
    if not text:
        return [item for _, item in kept]
    needle = text.strip().lower()
    aligned = blobs is not None and len(blobs) == len(items)
    return [
        item
        for i, item in kept
        if needle
        in (
            blobs[i]
            if aligned and blobs is not None
            else json.dumps(item, ensure_ascii=False).lower()
        )
    ]


def requested_states(query: Iterable[tuple[str, str]]) -> list[str]:
    """`states[]=…` and `states=…`, repeated or not."""
    return [value for key, value in query if key in ("states[]", "states")]


def apply_states(
    items: list[dict[str, Any]], codes: list[str], declared: Iterable[Any]
) -> list[dict[str, Any]]:
    """Keep the rows in the requested states; codes the dictionary does not declare are ignored."""
    known = {str(code) for code in declared}
    wanted = {code for code in codes if code in known}
    if not wanted:
        return items
    return [i for i in items if str((i.get("attributes") or {}).get("state")) in wanted]
