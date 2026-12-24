# boondmanager-mock

[![CI](https://github.com/LittleBigCode/boondmanager-mock/actions/workflows/ci.yml/badge.svg)](https://github.com/LittleBigCode/boondmanager-mock/actions/workflows/ci.yml)

Mock of the **BoondManager** API, shipped both as a **container image** and as
an **installable Python package**. Aligned with the official documentation
(the RAML spec at [doc.boondmanager.com/api-externe](https://doc.boondmanager.com/api-externe/))
and **verified against a real instance** (9.1.78.1, probed on 2026-07-30/31):
the latest comparison report — replayable with `scripts/compare_real.py` —
shows **zero structural difference** on every comparable module, error dialect
and profiles included ([`docs/comparisons/`](docs/comparisons/)).

## Start in one command

```bash
# Pre-built image from GitHub Container Registry (published by CI):
docker run -p 8000:8000 -e BOOND_MOCK_ADMIN_ENABLED=true \
    ghcr.io/littlebigcode/boondmanager-mock:latest

# Or build locally (admin plane open, evolution active):
docker compose up --build           # or: make up
curl http://localhost:8000/health

# Or locally without Docker:
make bootstrap && make run
```

The image (152 MB, non-root, built-in healthcheck — `depends_on:
condition: service_healthy` works on the consumer side) is built and
**published to `ghcr.io/littlebigcode/boondmanager-mock` by CI**
(`.github/workflows/ci.yml`): `:latest` on every push to `main`, `:X.Y.Z` on
`vX.Y.Z` tags, `:sha-…` for traceability — after a smoke test (the container
must boot and answer the dialect). Locally: `make image`.

## Default credentials

Everything is overridable through environment variables (see
[Configuration](#configuration)); out of the box the mock accepts:

| Role | Variable | Default value |
|---|---|---|
| `userToken` (JWT claim) | `BOOND_MOCK_USER_TOKEN` | `mock-user-token` |
| `clientToken` (JWT claim) | `BOOND_MOCK_CLIENT_TOKEN` | `mock-client-token` |
| `clientKey` (HS256 signing key) | `BOOND_MOCK_CLIENT_KEY` | `mock-client-key` |
| Basic auth — user | `BOOND_MOCK_BASIC_USER` | `demo@boreal-conseil.example` |
| Basic auth — password | `BOOND_MOCK_BASIC_PASSWORD` | `mock-password` |
| `/__admin` control plane | `BOOND_MOCK_ADMIN_TOKEN` | `mock-admin-token` (header `X-Mock-Admin-Token`; only mounted when `BOOND_MOCK_ADMIN_ENABLED=true`) |

**Client JWT** (same dialect as the real API — HS256, base64url without
padding, payload exactly `{"userToken","clientToken"}`). With the default
tokens the JWT is deterministic — ready to copy:

```bash
curl -H "X-Jwt-Client-Boondmanager: eyJhbGciOiAiSFMyNTYiLCAidHlwIjogIkpXVCJ9.eyJ1c2VyVG9rZW4iOiAibW9jay11c2VyLXRva2VuIiwgImNsaWVudFRva2VuIjogIm1vY2stY2xpZW50LXRva2VuIn0.-_gSmxda-Sy9SkTvswwmieG_nD3I1_fOoGdFxw5Nzdk" \
  http://localhost:8000/api/resources
```

To generate it yourself (needed as soon as you change the tokens):

```bash
python -c "from boondmanager_mock import build_client_jwt; \
           print(build_client_jwt('mock-user-token','mock-client-token','mock-client-key'))"
```

**Basic auth**, handy for manual exploration:

```bash
curl -u 'demo@boreal-conseil.example:mock-password' http://localhost:8000/api/resources
```

**Control plane** (failure injection, virtual clock, mutations):

```bash
curl -H 'X-Mock-Admin-Token: mock-admin-token' http://localhost:8000/__admin/state
```

Heads-up, as on the real API: a **missing** JWT yields `401`; a JWT that is
**present but badly signed** yields `422` with
`"422 - Signature verification failed"` — a 422 almost always means the
`clientKey` does not match the tokens.

## Two modes, both maintained

```python
# In-process — for test suites.
from fastapi.testclient import TestClient
import boondmanager_mock as mock

client = TestClient(mock.app, base_url="http://boondmanager-mock/api")
mock.state.reset()
```

Container mode (above) is the one used by compose files and CI sidecars. The
property to preserve: **the application the stack queries IS the one the tests
exercise.** Container mode is what makes the `/__admin` control plane
essential: outside the process, state can no longer be mutated in Python.

## Served collections

22 collections under `/api`, with the vendor's paths and JSON:API types:

| Search + profile `/{id}` | Search only | Profile only (search → 405, as in production) |
|---|---|---|
| `actions`, `agencies`, `banking-transactions`, `business-units`, `candidates`, `companies`, `contacts`, `invoices`, `opportunities`, `orders`, `payments`, `poles`, `projects`, `purchases`, `resources`, `roles`, `times-reports`² | `absences`, `expenses`, `times` | `contracts`¹, `deliveries`¹ |

Plus `resources/{id}/administrative` (the administrative tab — **THE official
path to contracts**: `contracts` relationship + `included`, then
`GET /contracts/{id}` for the full salary detail; see
[`docs/EXTRACTION.md`](docs/EXTRACTION.md)), `resources/{id}/information`
(0.16.0: the information tab — personal details and `informationComments`, a
free text no other route serves), `resources/{id}/advantages` (the
« Avantages versés » tab — **where variable pay lives**: one dated row per
payment, sparse, no cursor, no bulk collection;
[comparisons/2026-09-10.md](docs/comparisons/2026-09-10.md)),
`resources/{id}/technical-data` (the résumé tab),
`companies/{id}/information` (the company information tab — **the only place
the group linkage lives**: `parentCompany` + `subsidiaries`, observed
2026-09-13; neither the search nor the profile carries it) and
`application/current-user` (credentials smoke test).

¹ `GET` search does not exist in production (405 observed): the mock replies
405 the same way, and the data is reached through `/{id}` and relationships.
² the `startMonth`/`endMonth` window is REQUIRED — 422 with business code 1017
otherwise, as in production.

## The reproduced dialect

| Aspect | Behaviour |
|---|---|
| Authentication | HS256 JWT in `X-Jwt-Client-Boondmanager`, base64url **without padding**, payload exactly `{"userToken","clientToken"}`. Basic auth accepted too. |
| Rejection | JWT **absent** → `401`. JWT **present but invalid** → `422`, not 401. |
| List envelope | `{"data", "included", "meta"}` — the full observed meta: `version`, `androidMinVersion`, `iosMinVersion`, `isLogged`, `language`, `timestamp`, `login`, `customer`, `totals.rows` + per-module keys (`solr`, `conditionalFields`, `resetCache`, `hasOpportunityAlerts`) |
| Profile envelope | same meta without `totals`; the `resources/{id}`, `projects/{id}`, `contracts/{id}`, `administrative` and `technical-data` profiles serve the REAL PROFILE shapes (≠ search) |
| Errors | the REAL envelope: meta present even on errors (`isLogged:false`/`"en"` outside a session), entries `{status, code, detail, title\|source}`, messages `HTTP 404 (GET /api/…)`, `422 - Signature verification failed` + `source.parameter: xJwtClient`, 1017 per missing parameter |
| `included` | related entities in reduced per-module shapes (agency → `name`, resource → `firstName`/`lastName`…), transitive closure; absent from modules that do not declare it (absences, expenses, agencies, poles, roles) |
| Identifiers | integers **as strings** (`^[1-9][0-9]*$`) — and **composite on `/times`** (`regular_1`, `exceptional_…`), lowercase types (`timesreport`, `bankingtransaction`…) |
| Timestamps | `2026-03-12T09:24:00+0100` — Europe/Paris offset WITHOUT a colon |
| Pagination | `page` (1-based) / `maxResults`: default 30, maximum 500 — **100 on `/actions`** — and above the maximum a **silent fall-back to 30 rows**; `agencies`, `poles`, `business-units` are not paginated (measured 2026-09-29) |
| Sorting | `sort` + `order`, only for keys in the module's official `sortList` — any other key (`sort=id` included) is ignored; without `sort`, **descending dates** (`updateDate` on resources and companies, `startDate` on actions) — see [`docs/features/ordering.md`](docs/features/ordering.md) |
| Narrowing | **no `companyId`/`projectId`/`orderId` parameter**: accepted and ignored, the whole table comes back. A linked record is selected by a **reference in `keywords`** — `CSOC<id>` (company), `PRJ<id>` (project), `BDC<id>` (order), `FACT<id>` (invoice)…: an invoice belongs to its order, that order's project and the project's company; references are ANDed; a missing record answers nothing. **`states[]=<n>`** (or `states=<n>`) on `/invoices` and `/orders`; a code the dictionary does not declare is ignored (measured 2026-12-18, [`src/boondmanager_mock/filters.py`](src/boondmanager_mock/filters.py)) |
| State codes | invoices **0 edited, 1 transmitted, 2 unpaid, 3 paid** (2 is not « paid »: before 0.13.0 the mock said it was); orders **0 archived, 1 current** — measured on a production tenant, 2026-12-18 |
| Incremental | **`period=updated|created` + `startDate`/`endDate`** (official, day granularity); **`period=inProgress`** on `/times` (row date); `updatedSince=<ISO-8601>` is IGNORED, like the vendor, unless `BOOND_MOCK_UPDATED_SINCE=true` |

## The dataset: “Boréal Conseil”

ONE dataset, realistic and coherent end to end — a French consulting firm of
34 people, 3 agencies, 4 business units, 6 poles: candidates → hires (chained
fixed-term → permanent contracts, official `monthlySalary`); clients →
contacts → opportunities → won projects → deliveries (daily rate by
seniority) → orders → **monthly invoices computed from the SAME worked days as
the time rows** → banking transactions for the settlements; supplier
purchases → payments; timesheets, absences and expenses attached to their
reports. Every cross-reference resolves — a test enforces it.

Default seed 42 (`BOOND_MOCK_SEED`), rebuild via
`POST /__admin/reset {"seed": 7}`.

The dataset content is deliberately French (names, job titles, action notes):
it mirrors what a real French tenant returns, which keeps comparisons honest.

## Write routes (0.13.0)

The mock used to be read-only. These routes are the vendor's (paths, methods,
parameters from the official RAML, compared in
[`docs/comparisons/2026-12-06.md`](docs/comparisons/2026-12-06.md)); every one
goes through the same authentication and injected failures as a read.

| Route | Effect |
|---|---|
| `POST /api/times-reports/{id}/validate` `?expectedValidator=` | `waitingForValidation` → `validated` |
| `POST /api/times-reports/{id}/unvalidate` `?expectedValidator=` | `validated` → `waitingForValidation` |
| `POST /api/times-reports/{id}/reject` `?expectedValidator=&reason=&rejectTypeOf=` (or the RAML's `data` body) | `waitingForValidation` → `rejected` |
| `GET /api/expenses-reports/{id}` | the report an expense row belongs to |
| `POST /api/expenses-reports/{id}/validate`, `/unvalidate`, `/reject` | same machine; the state is the **report's**, carried by every one of its lines in `/api/expenses` |
| `POST /api/expenses-reports` (0.14.0) | a person's report for a `term`, a draft (`savedAndNoValidation`); `422 3804` when the person has one for that month |
| `PUT /api/expenses-reports/{id}` (0.14.0) | sets `actualExpenses`, **replacing** the array (a line not sent is deleted, one sent by `id` keeps its receipt); a draft only |
| `GET /api/resources/{id}/expenses-reports` (0.14.0) | the person's reports, newest month first |
| `GET /api/agencies/{id}/activity-expenses` (0.14.0) | the agency's `expenseTypes` (one no longer in use) |
| `POST /api/purchases` (0.15.0) | a purchase; a monthly one (`subscription` 1) with `startDate`/`endDate` gets one scheduled payment (`state` 3) per month |
| `GET`/`PUT /api/purchases/{id}/information` (0.15.0) | its information tab; the PUT merges attributes (and relationships) |
| `POST /api/{path}`, `DELETE /api/{path}/{id}` (0.17.0) | create and delete a company, contact, opportunity, project, order, candidate, resource, action or delivery (`DELETE` for a purchase too) |
| `PUT /api/{path}/{id}/information` (0.17.0) | what is sent is merged; `PUT /api/{path}/{id}` for an action or a delivery, which have no tab |
| `GET /api/{path}/{id}/information` (0.17.0) | the information tab of a contact, opportunity, project, order or candidate |
| `GET /api/purchases/{id}/payments` (0.15.0) | its payments, search-like rows (no `informationComments`, no `files`) |
| `POST /api/payments`, `PUT`/`DELETE /api/payments/{id}` (0.15.0) | a payment on a purchase; the PUT merges attributes, a `state` the dictionary does not declare is a `422`; `GET /api/payments/{id}` carries the detail's fields and `files` |
| `POST /api/documents` (multipart), `GET`/`DELETE /api/documents/{id}` (0.15.0) | attach a `file` (or a `fileUrl`) to a `payment` or `purchase`; download it; delete it |
| `POST /api/invoices?method=legacy` | creates a **draft** (state 0) from `invoiceRecords` on an `order`; totals computed by the mock; `422 4324` above the ordered turnover |
| `DELETE /api/invoices/{id}` | a draft only (`422` otherwise) |

A transition from the wrong state, a missing `expectedValidator`, `reason` or
a malformed invoice is a `422` Boond envelope and writes nothing. The four
expenses report routes of 0.14.0 come from the public OpenAPI and were never
written to a tenant: what is assumed (above all that a PUT replaces the lines)
is in `docs/UNVERIFIED-FIELDS.md`, section 8. The purchase, payment and
document routes of 0.15.0 follow shapes read on a tenant (a company card's
yearly purchase and its monthly payments) but were never written to one either:
section 9.

Not the vendor's, so outside `/api` and outside the contract:
`GET /__fixtures/deliveries` (the vendor has **no** list of deliveries,
`GET /api/deliveries` stays `405`, a test pins it) and
`GET /__admin/writes` (journal of every accepted write since the last reset,
to assert on what a client wrote).

## Time evolution — for incremental extraction

The dataset **lives**: one scripted event per minute (configurable) — new CRM
actions, enriched profiles, consultants **staffed/unstaffed** (delivery
created or closed, `availability` flipped), invoices settled with their
banking transaction, opportunities advancing, timesheets validated, new
contacts. Every event pushes `updateDate` past the base dataset ceiling: a
`period=updated&startDate=2026-07-14` cursor only sees the delta.

- the SEQUENCE depends only on the seed (replayable); only the NUMBER of
  applied events depends on elapsed time;
- `POST /__admin/clock {"advance_seconds": 3600}` fast-forwards company life
  without waiting;
- `GET /__admin/state` exposes the event journal — proof of what an
  incremental extraction should have seen;
- `BOOND_MOCK_EVOLUTION=false` (or interval 0) freezes everything.

**Ordering is STABLE by default, and date-sorted** — that is what the real API
does (measured): two identical calls return the same sequence, most recent
first. Modifying a record moves it to the head, which is exactly how a real
scan drifts. Instability remains available as an opt-in
(`BOOND_MOCK_STABLE_ORDER=false` or the `unstable_order` injection). See
[`docs/features/ordering.md`](docs/features/ordering.md).

## Failure modes

“The point of the mock is to reproduce failure modes, not just happy paths.”
All driveable over HTTP via `/__admin/inject`:

| `kind` | Reproduces |
|---|---|
| `rate_limit` | `429` with `Retry-After` after N requests |
| `status` | transient `500`/`503` (a `times` counter) or persistent ones; with `after_requests`, only past the N-th call on the path (since 0.12.0) |
| `latency` | slow responses, to exercise timeouts |
| `page_drift` | one record served on two consecutive pages — the classic cause of silent duplication |
| `auth_reject` | authentication rejection with the right status code |
| `unstable_order` | enables ordering instability (pagination chaos), on its `scope` only (since 0.12.0) |
| `page_cap` | pages beyond `after_page` come back empty while `totals.rows` is unchanged: a walk that looks finished and is not (0.12.0) |
| `maxresults_cap` | a `maxResults` above `limit` falls back to the default 30 rows, like the vendor above its own cap (0.12.0) |
| `ignore_period` | the `period` filter is accepted and not applied — the response does not narrow (0.12.0) |

Every rule takes `scope` (a glob on the path) and `times`; any other option
must be one its kind reads. **An option the kind does not read is refused
(422)** and the message lists the ones it reads — until 0.12.0 it was dropped
silently, so `after_requests` on a `status` rule fired on the first call.

And to simulate source-side changes: `POST /__admin/mutate` (bumps
`updateDate`), `POST /__admin/delete`:

| Body | Effect |
|---|---|
| `{"collection": "resources", "id": "8"}` | **logical** deletion via `isDeleted` (the default) |
| `{"collection": "resources", "id": "8", "mode": "hard"}` | **physical** deletion, what the vendor does: gone from lists, totals, and its detail view is a 404 (0.12.0) |
| `{…, "mode": "hard", "after_page": 1}` | the same, right after page 1 of the next walk of that collection: the middle of a read (0.12.0) |

An unknown `mode`, or `after_page` without `"mode": "hard"`, is refused (422).
`GET /__admin/state` exposes `total_requests` (every call under `/api`, routed
or not), `refused_methods` (405s) and `pending_deletions`. To prove a consumer writes
nothing, read `GET /__admin/writes` as well: since 0.17.0 the vendor's write
routes are served, so a write is no longer a 405.

`mutate` patches **attributes and relationships**, key by key:

```jsonc
{"collection": "resources", "id": "3",
 "attributes":    {"state": 0},                 // a departure
 "relationships": {"mainManager": "5",          // bare id — type is preserved
                   "agency": {"data": {"id": "2", "type": "agency"}}}}
```

Relationships matter because `mainManager` and `agency` are relationships in
the vendor's dialect, not attributes — so without them this control plane
cannot simulate a reporting-line change or a re-assignment, the two mutations
any consumer deriving **access rights** from an org chart has to exercise.

> A key that exists on neither side is **rejected (400)**, and the message
> lists the record's relationships. Patching `attributes: {"main_manager_id":
> …}` — the column name seen downstream, not the relationship name — used to
> answer `200 {"status": "mutated"}` and change nothing, so the downstream
> scenario went green having exercised nothing.

> `isDeleted` is a **mock affordance, absent from every default payload** since
> 0.6.0 — the vendor exposes it on none of its eighteen collections (probed
> 2026-08-12). Only `/__admin/delete` sets it. A consumer must therefore read
> its absence as « not deleted »: `not is_deleted` over a NULL column yields
> NULL, hence an empty result set with no error. See
> [docs/UNVERIFIED-FIELDS.md](docs/UNVERIFIED-FIELDS.md) §1.

## Compensation

Served as a **file**, at `/__fixtures/remuneration.csv`, deliberately
**outside `/api`**. Amounts are derived from the official `monthlySalary`
field of `/api/contracts/{id}` — the CSV remains for consumers that expected
it.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BOOND_MOCK_USER_TOKEN` | `mock-user-token` | JWT `userToken` claim |
| `BOOND_MOCK_CLIENT_TOKEN` | `mock-client-token` | `clientToken` claim |
| `BOOND_MOCK_CLIENT_KEY` | `mock-client-key` | HS256 signing key |
| `BOOND_MOCK_BASIC_USER` / `_PASSWORD` | `demo@boreal-conseil.example` / `mock-password` | Basic auth |
| `BOOND_MOCK_SEED` | `42` | dataset seed |
| `BOOND_MOCK_EVOLUTION` | `true` | enables time evolution |
| `BOOND_MOCK_EVOLUTION_INTERVAL` | `60` | seconds between two events |
| `BOOND_MOCK_ADMIN_ENABLED` | `false` | mounts `/__admin` (absent otherwise, not merely forbidden) |
| `BOOND_MOCK_ADMIN_TOKEN` | `mock-admin-token` | `X-Mock-Admin-Token` header |
| `BOOND_MOCK_STABLE_ORDER` | `true` | stable ordering (like production); `false` = pagination chaos |
| `BOOND_MOCK_UPDATED_SINCE` | `false` | honours the `updatedSince` / `filter[updateDate][gte]` affordance, which the real API ignores |
| `BOOND_MOCK_CUSTOMER` | `boreal-conseil` | tenant announced in `meta.customer` |
| `BOOND_MOCK_FORBIDDEN_COLLECTIONS` | — | collections answered with 403 — simulates a narrow-perimeter user token |
| `BOOND_MOCK_COMPENSATION_MODE` | `csv` | `absent` / `csv` |
| `BOOND_MOCK_RATE_LIMIT_AFTER` | — | permanent rate limit (reset baseline) |

Since 0.2.0, the `ophelie`/`insights360` profiles and their variables
(`BOOND_MOCK_DATASET_PROFILE`, `BOOND_MOCK_UPN_DOMAIN`) are gone: one single
dataset, more complete than both combined.

## Development

```bash
make bootstrap   # uv sync
make test        # pytest — dialect, 22 collections, evolution, failure modes
make lint        # ruff + strict mypy
make contract    # regenerates contracts/boondmanager.openapi.yaml
make run         # local uvicorn, admin plane open
```

### Replaying the comparison against a real instance

```bash
export BOOND_REAL_CLIENT_TOKEN=… BOOND_REAL_CLIENT_KEY=… BOOND_REAL_USER_TOKEN=…
make run &  # or docker compose up
python scripts/compare_real.py --output docs/comparisons/$(date +%F).md
```

GET only, structures only (keys, types, status codes — never a business
value): the report is safe to commit. The only differences shown should be the
documented ones from the matrix in
[`docs/UNVERIFIED-FIELDS.md`](docs/UNVERIFIED-FIELDS.md).

The committed OpenAPI contract describes the served dialect; any field not
backed by the official documentation or by live observation is flagged
`x-boond-confidence: unverified` and recorded in the registry — a test fails
otherwise.
