# Lookup Endpoints Only (Filtered)

This file lists **only lookup/search/catalog endpoints** used by the repo — i.e., endpoints that *fetch reference data*, *resolve IDs*, or *search for existing records*.

It intentionally excludes create/update/delete (POST create, PATCH edit, etc.).

---

## Internal (FastAPI) lookup/search endpoints

### GET `/companies_search?name=...` (or `?q=...`)

- **Use**: Search all companies by name (Owner / Acquirer picker).
- **Proxies**: Xano `GET /api:8Bv5PK4I/new_company?name=...`
- **Returns**: array of company rows (blank-name rows filtered out).

### GET `/counterparty_company_lookup?company_name=...`

- **Use**: Check whether a counterparty company already exists in DB (CE “Check” button).
- **Proxies**: Xano `GET /api:8Bv5PK4I/check_counterpaty?company_name=...`
- **Returns**: `{ id, found, ... }` (plus optional name/website/linkedin metadata).

### GET `/investors_search?q=...&page=...&per_page=...`

- **Use**: Search investors for the investor multi-select picker.
- **Proxies**: Xano `GET /api:y4OAXSVm/investors_with_d_a_list`
- **Query params**: `q`, `page` (default 1), `per_page` (default 25)

### POST `/api/search_company_headquarters`

- **Use**: Find/normalize company HQ location (city/state/country). Also supports a “state lookup only” fast path when caller already has `city` + `country`.
- **Body**:

```json
{ "company": "Acme", "website": "https://acme.com", "city": "", "country": "" }
```

- **Returns**:

```json
{ "city": "", "state": "", "country": "" }
```

### POST `/api/search_company_linkedin`

- **Use**: Recover the current LinkedIn company URL for a company whose old LinkedIn URL/slug is stale.
- **Body**:

```json
{ "company": "Acme", "website": "https://acme.com", "old_linkedin_url": "https://www.linkedin.com/company/acme-old/" }
```

- **Returns**:

```json
{
  "linkedin_url": "https://www.linkedin.com/company/acme/",
  "source": "xano",
  "matched_by": "website_domain",
  "query_used": "https://acme.com",
  "queries_used": ["https://acme.com"],
  "changed": true,
  "old_linkedin_url": "https://www.linkedin.com/company/acme-old/",
  "company": "Acme",
  "website": "https://acme.com"
}
```

### POST `/api/search_individual_linkedin`

- **Use**: Find an individual's LinkedIn URL (and sometimes location).
- **Body**:

```json
{ "name": "John Smith", "company": "Acme", "position": "CFO" }
```

- **Returns**:

```json
{ "linkedin_url": "https://...", "location": { "city": "", "state": "", "country": "" }, "query": "..." }
```

### POST `/api/search_individual_location`

- **Use**: Infer an individual's location (city/state/country).
- **Body**:

```json
{ "name": "Mary Meeker", "company": "", "position": "", "linkedin_url": "" }
```

- **Returns**:

```json
{ "city": "", "state": "", "country": "" }
```

### POST `/extract_event_meta`

- **Use**: Lightweight extraction from an announcement page (title/date/description + investment heuristics).
- **Body**:

```json
{ "url": "https://example.com/press-release" }
```

- **Returns** (shape):

```json
{
  "title": "",
  "announcement_date": "YYYY-MM-DD",
  "long_description": "",
  "funding_stage": "",
  "investment_amount_m": 0,
  "investment_currency": "USD"
}
```

---

## External (Xano) lookup/catalog/search endpoints

> **Xano base**: `https://xdil-abvj-o7rq.e2.xano.io`

### Company existence / pre-check / search

#### GET `/api:8Bv5PK4I/get_company_by_url?website_url=...`

- **Use**: Check if company exists by website URL (pre-check on analyze/refresh).
- **Query params**: `website_url`
- **Returns**: list or object containing at least `id` when found.

#### GET `/api:8Bv5PK4I/new_company?name=...`

- **Use**: Search companies by name (also proxied via FastAPI `/companies_search`).
- **Query params**: `name`
- **Returns**: array of company rows.

#### GET `/api:8Bv5PK4I/Get_new_company/{company_id}`

- **Use**: Fetch full company record by internal ID.
- **Returns**: company payload used to hydrate DB panels (includes nested `_locations`, `_ownership_type`, sectors, etc.).

#### GET `/api:8Bv5PK4I/company_overview?company_id=...`

- **Use**: Fetch richer overview/financials for the DB overview panel.
- **Query params**: `company_id`
- **Returns**: array (UI reads first row) with name, location, business focus, sectors, ownership type, year founded, financial blocks, etc.

### Sector catalogs & lookups

#### GET `/api:8Bv5PK4I/get_sectors`

- **Use**: Fetch sectors catalog for dropdowns / multi-select.
- **Returns**: array of `{ id, sector_name }` (or `{ id, name }`).

#### GET `/api:8Bv5PK4I/sectors_lookup?sector_name=...`

- **Use**: Resolve sector name → sector ID (UI also applies a local synonym map before calling).
- **Query params**: `sector_name`
- **Returns**: `{ id: number, ... }` when found.

### Business focus catalogs & lookups

#### GET `/api:8Bv5PK4I/business_focuses`

- **Use**: Fetch business focus catalog for dropdowns.
- **Returns**: array of `{ id, business_focus }` (or `{ id, name }`).

#### GET `/api:8Bv5PK4I/business_focus_lookup?business_focus_title=...`

- **Use**: Resolve business focus title → ID.
- **Query params**: `business_focus_title`
- **Returns**: `{ id: number, ... }` when found.

### Job title catalogs & lookups

#### GET `/api:8Bv5PK4I/job_titles_list`

- **Use**: Fetch job titles catalog for dropdowns.
- **Returns**: array of `{ id, job_title }` (or `{ id, title/name }`).

#### GET `/api:8Bv5PK4I/job_title_lookup?job_title=...`

- **Use**: Resolve job title text → job title ID (supports compound titles via split + normalize).
- **Query params**: `job_title`
- **Returns**: `{ id: number, ... }` when found.

### Counterparty role catalog

#### GET `/api:8Bv5PK4I/counterparty_roles`

- **Use**: Fetch counterparty role/type catalog for CE counterparty dropdowns (Target, Acquirer, Investor, Advisor, etc.).
- **Returns**: array of `{ id, counterparty_status }` (UI normalizes to `{ id, name }`).
- **Note**: Older docs refer to `/counterparty_types`; the UI and backend actually call **`counterparty_roles`**.

### Currency catalog

#### GET `/api:8Bv5PK4I/currency_lookup`

- **Use**: Fetch currency catalog (match ISO code → `currency_id` in UI).
- **Returns**: array of `{ id, Currency }` (shape may vary slightly by schema).

### Year lookup

#### GET `/api:8Bv5PK4I/years_lookup?year=...`

- **Use**: Resolve a year like `"2012"` → internal year record ID (year founded, revenue year, EV year, EBITDA year).
- **Query params**: `year`
- **Returns**: `{ id: number, ... }` when found.

### Location lookups & catalog

#### GET `/api:8Bv5PK4I/get_location?city=...&state=...&country=...`

- **Use**: Resolve (city/state/country) → `locations_id` when saving company/individual records programmatically.
- **Query params**: `city`, `state`, `country` (state may be empty)
- **Returns**: one of several handled shapes:
  - `{ "id": number }`
  - `{ "locations_id": number }`
  - `{ "location": { "id": number } }`
  - `{ "_locations": { "id": number } }`

#### GET `/api:8KyIulob/locations?search=...&limit=...`

- **Use**: Searchable location picker catalog (typeahead UI widget).
- **Query params**: `search` (min 2 chars), `limit` (default 10, UI paginates with “Load more…”)
- **Returns**: array of location rows, e.g. `{ id, City, State__Province__County, Country, display_label }`.

### “Does this counterparty company exist?” lookup

#### GET `/api:8Bv5PK4I/check_counterpaty?linkedin_url=...&company_name=...`

- **Use**: Find an existing company ID for counterparties.
- **Query params**: `linkedin_url`, `company_name` (UI Check button often sends `company_name` only via `/counterparty_company_lookup`)
- **Returns**: object containing `id` when found (plus optional metadata like name/website/linkedin).

### Individual lookup / search

#### GET `/api:8Bv5PK4I/individuals/get_by_linkedin?linkedin_url=...&name=...`

- **Use**: Find an individual (and sometimes a role ID) by LinkedIn URL + name.
- **Query params**: `linkedin_url`, `name`
- **Returns**: variable shapes (UI normalizes):
  - `{ result1: {...}, role: [{id: ...}] }`
  - `{ ...row... }`
  - `[ { ...row... } ]`

#### GET `/api:8Bv5PK4I/search_individual?...`

- **Use**: Search individuals before create/link.
- **Query params**: `name`, `linkedin_url` (assembled via `URLSearchParams()`)
- **Returns**: UI expects `{ exists: true, individual_id: 123 }` when found.

#### GET `/api:8Bv5PK4I/company_individuals?company_id=...`

- **Use**: Fetch DB management/individuals for a company.
- **Query params**: `company_id`
- **Returns**: array of individual/role rows.

### Corporate event lookup / fetch

#### GET `/api:8Bv5PK4I/query_existing_corporate_event?description=...`

- **Use**: Resolve event description text → event ID (when event ID isn’t already known in UI).
- **Query params**: `description`
- **Returns**: `{ id: number, ... }` when found.

#### GET `/api:8Bv5PK4I/company_events?company_id=...`

- **Use**: Fetch all corporate events for a company (primary DB events panel source).
- **Query params**: `company_id`
- **Returns**: array of event rows with dates, deal type/status, investment/deal terms, counterparties, etc.

#### GET `/api:8Bv5PK4I/corporate_event?corporate_events_id=...`

- **Use**: Fetch a single event with richer counterparty hydration (fallback when `company_events` is eventually consistent after create/update).
- **Query params**: `corporate_events_id`
- **Returns**: event object directly, or `{ result1: {...}, counterparties: [...] }`.

#### GET `/api:y4OAXSVm/Get_investors_corporate_events?new_company_id=...`

- **Use**: Alternate corporate-events fetch used by `server.py` / legacy paths.
- **Query params**: `new_company_id`
- **Returns**: events list (shape similar to `company_events`).

### Investor search (separate Xano API group)

#### GET `/api:y4OAXSVm/investors_with_d_a_list?page=...&per_page=...&Search_Query=...`

- **Use**: Paginated investor search (proxied via FastAPI `/investors_search`).
- **Query params**: `page`, `per_page`, `Search_Query`
- **Returns**: paginated investor list for the UI picker.

---

## UI-local catalogs (no Xano API)

These reference lists are **hardcoded in `templates/index.html`** (not fetched from Xano). IDs/enums must match the database schema.

### Ownership types (`OWNERSHIP_TYPES`)

Used for overview dropdown + `ownership_type_id` resolution. Examples:

| id | type |
|----|------|
| 1 | Private Equity |
| 2 | Private |
| 3 | Venture Capital |
| 4 | Acquired |
| 5 | Subsidiary |
| 7 | Public |
| 21 | Employee-Owned |
| … | (22 total entries — see `OWNERSHIP_TYPES` in `templates/index.html`) |

AI-detected ownership labels are fuzzy-mapped to these IDs via `getOwnershipTypeId()` / `fuzzyOwnershipTypeId()`.

### Deal types (`DEAL_TYPES`)

17-value enum for corporate events: Acquisition, Sale, IPO, MBO, Investment, Strategic Review, Divestment, Restructuring, Dual track, Closing, Grant, Debt financing, Bankruptcy, Reorganisation, Employee tender offer, Rebrand, Partnership.

### Deal statuses (`DEAL_STATUSES`)

Not yet launched, Completed, Strategic Review, In Exclusivity, In Market, Deal Prep.

### EV source types (`EV_SOURCE_TYPES`)

Estimate, Proprietary Intelligence, Public.

### EV bands (`EV_BANDS`)

12 dollar ranges from `$0-5m` through `$10,001-20,000m`.

---

## Quick reference — catalog vs lookup

| Domain | Catalog (list all) | Lookup (name → ID) |
|--------|-------------------|-------------------|
| Sectors | `get_sectors` | `sectors_lookup` |
| Business focus | `business_focuses` | `business_focus_lookup` |
| Job titles | `job_titles_list` | `job_title_lookup` |
| Counterparty roles | `counterparty_roles` | — (select by ID from catalog) |
| Currencies | `currency_lookup` | match code client-side |
| Years | — | `years_lookup` |
| Locations (search UI) | `api:8KyIulob/locations` | — |
| Locations (save/resolve) | — | `get_location` |
| Ownership types | UI-local `OWNERSHIP_TYPES` | label → ID in JS |
| Companies | `new_company` (search) | `get_company_by_url`, `Get_new_company/{id}` |
| Individuals | — | `individuals/get_by_linkedin`, `search_individual` |
| Corporate events | `company_events`, `Get_investors_corporate_events` | `query_existing_corporate_event`, `corporate_event` |
