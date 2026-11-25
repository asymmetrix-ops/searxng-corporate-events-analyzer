# CMS Analyze UI — Pending Feature Endpoints

Endpoints used by the **legacy analyze UI** (`templates/index.html`) for features **not yet wired into the new CMS analyze UI**.

Reference implementation: `templates/index.html` (JS helpers) + `search-engine-v2-export/docs/DATA_MAPPING.json`.

---

## Base URLs

| Layer | Base URL | Notes |
|-------|----------|-------|
| **FastAPI app** (local) | `http://localhost:8000` | Main repo: `server.py`. CMS export: `search-engine-v2-export/cms_server.py` (subset of proxies only). |
| **Xano** | `https://xdil-abvj-o7rq.e2.xano.io` | Most write/read persistence calls hit Xano **directly from the browser**. |
| **Xano API group** | `/api:8Bv5PK4I/...` | Corporate events, companies, counterparties, individuals. |

> **Auth:** Browser Xano calls may work without a token if Xano CORS is open. Server-side proxies (`/counterparty_company_lookup`, `/investors_search`, …) use `XANO_EMAIL` / `XANO_PASSWORD` bearer auth from `xano_client.py`. Session auth for the CMS uses `/api/auth/login`.

Replace `$XANO` and `$APP` below:

```bash
export XANO="https://xdil-abvj-o7rq.e2.xano.io"
export APP="http://localhost:8000"
```

---

## 1. Inline per-field save (💾 buttons)

Each 💾 button PATCHes **one field** (or a small nested object) without opening the full edit form. Lookups run first when the field stores a foreign-key ID.

### 1a. Company overview fields → Xano

**Endpoint:** `PATCH $XANO/api:8Bv5PK4I/edit_company/{company_id}`

**Body shape:**

```json
{
  "new_company_id": 123,
  "updates": { "...single field or nested block..." }
}
```

**Legacy JS:** `createSaveBtn()` → `edit_company`

| UI field | Pre-lookup (if needed) | `updates` key |
|----------|------------------------|---------------|
| Website | — | `{ "url": "https://..." }` |
| LinkedIn | — | `{ "linkedin_data": { "LinkedIn_URL": "https://..." } }` |
| Primary business focus | `GET .../business_focus_lookup?business_focus_title=...` | `{ "primary_business_focus_id": [74] }` |
| Year founded | `GET .../years_lookup?year=2012` | `{ "year_founded": 77 }` |
| Ownership type | — (local enum → ID) | `{ "ownership_type_id": 5 }` |
| Sectors | `GET .../sectors_lookup` / `get_sectors` | `{ "sectors_id": [1, 2] }` |
| Location | `GET .../get_location?city=&state=&country=` | `{ "locations_id": 999 }` |
| Financials block | `GET .../currency_lookup`, `years_lookup` | `{ "investment": {...}, "revenues": {...}, "ev_data": {...}, "EBITDA": {...} }` |
| Owner / Acquirer | `GET $APP/investors_search?q=...` | `{ "investors": "Accel, Sequoia", "investors_new_company": [101, 102] }` |

**Example — save year founded:**

```bash
# 1) Resolve year → internal ID
curl -s "$XANO/api:8Bv5PK4I/years_lookup?year=2012"

# 2) Patch company
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_company/123" \
  -H "Content-Type: application/json" \
  -d '{
    "new_company_id": 123,
    "updates": { "year_founded": 77 }
  }'
```

**Example — save LinkedIn URL:**

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_company/123" \
  -H "Content-Type: application/json" \
  -d '{
    "new_company_id": 123,
    "updates": {
      "linkedin_data": { "LinkedIn_URL": "https://www.linkedin.com/company/acme/" }
    }
  }'
```

**FastAPI assist (HQ only, not a Xano save):**

```bash
curl -s -X POST "$APP/api/search_company_headquarters" \
  -H "Content-Type: application/json" \
  -d '{ "company": "Acme", "website": "https://acme.com", "city": "", "country": "" }'
```

---

### 1b. Corporate event fields → Xano

**Endpoint:** `PATCH $XANO/api:8Bv5PK4I/edit_corporate_event/{event_id}`

**Body shape:**

```json
{
  "event_id": 999,
  "updates": { "...partial event..." }
}
```

**Legacy JS:** `createFieldSaveBtn()` / `editCorporateEventInDb()`

**Resolve event ID first** (if not already known from card state):

```bash
curl -s "$XANO/api:8Bv5PK4I/query_existing_corporate_event?description=Company%20A%20acquired%20Company%20B"
# → { "id": 999, ... }
```

| UI field | `updates` key |
|----------|---------------|
| Title | `{ "description": "Short title" }` |
| Announcement date | `{ "announcement_date": "2025-01-15" }` |
| Closed date | `{ "closed_date": "2025-03-01" }` |
| Deal type / status | `{ "deal_type": "Acquisition" }` / `{ "deal_status": "Completed" }` |
| Long description | `{ "long_description": "..." }` |
| Source URL | `{ "source_url": "https://..." }` |
| Investment block | `{ "investment_data": { "investment_amount_m": 200, "currency_id": 15, "Funding_stage": "Series A", "investment_amount_source": "https://..." } }` |
| Deal terms block | `{ "deal_terms_data": { "deal_terms": "...", "deal_terms_source": "https://..." } }` |
| EV block | `{ "ev_data": { "enterprise_value_m": "250", "ev_band": "$101-250m", "EV_source_type": "Public", "ev_source": "https://...", "currency_id": 15 } }` |
| True EV disclosed flag | `{ "True_EV_and_Revs_or_EBITDA_disclosed": true }` |
| Publish | `{ "ready_to_publish": true }` |

**Example — save announcement date:**

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_corporate_event/999" \
  -H "Content-Type: application/json" \
  -d '{
    "event_id": 999,
    "updates": { "announcement_date": "2025-01-15" }
  }'
```

**Example — save investment amount:**

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_corporate_event/999" \
  -H "Content-Type: application/json" \
  -d '{
    "event_id": 999,
    "updates": {
      "investment_data": {
        "investment_amount_m": 200,
        "currency_id": 15,
        "Funding_stage": "Series A"
      }
    }
  }'
```

---

### 1c. Individual fields → Xano

**Endpoint:** `PATCH $XANO/api:8Bv5PK4I/update_individual/{role_id}`

**Legacy JS:** `saveIndividualField()` → sends **all current field values** merged with the changed field (prevents PATCH from clearing other columns).

**Body shape:**

```json
{
  "role_id": 1234,
  "name": "Jane Doe",
  "status": "Current",
  "bio": "...",
  "linkedin_url": "https://linkedin.com/in/...",
  "current_employer_url": "https://...",
  "location_id": 999,
  "job_title_id": 12,
  "job_titles_id": [12, 34]
}
```

**Pre-requisites:**

1. Company must exist in DB (`window._dbCompanyId`).
2. Resolve `role_id` via lookup:

```bash
curl -s "$XANO/api:8Bv5PK4I/individuals/get_by_linkedin?linkedin_url=...&name=Jane%20Doe"
```

**Supporting lookups:**

```bash
# Job title text → ID
curl -s "$XANO/api:8Bv5PK4I/job_title_lookup?job_title=CFO"

# Location text → locations_id
curl -s "$XANO/api:8Bv5PK4I/get_location?city=London&state=&country=United%20Kingdom"
```

**Example — save bio only (legacy sends full merged payload):**

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/update_individual/1234" \
  -H "Content-Type: application/json" \
  -d '{
    "role_id": 1234,
    "name": "Jane Doe",
    "status": "Current",
    "bio": "Updated bio text",
    "linkedin_url": "https://linkedin.com/in/janedoe",
    "location_id": 999,
    "job_title_id": 12,
    "job_titles_id": [12]
  }'
```

---

### 1d. Counterparty fields → Xano

**Endpoint:** `PATCH $XANO/api:8Bv5PK4I/edit_counterparty/{counterparty_id}`

**Body shape:**

```json
{
  "counterparty_id": 2528,
  "updates": {
    "counterparty_type_id": 17,
    "company_name": "Target Co",
    "company_id": 456,
    "company_url": "https://target.com",
    "press_release_url": "https://..."
  }
}
```

**Legacy JS:** `editCounterpartyInDb()` (full-form “💾 Save Changes”; same endpoint as inline counterparty edits)

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_counterparty/2528" \
  -H "Content-Type: application/json" \
  -d '{
    "counterparty_id": 2528,
    "updates": {
      "counterparty_type_id": 17,
      "company_url": "https://target.com",
      "press_release_url": "https://example.com/press-release"
    }
  }'
```

---

## 2. Create counterparty companies directly from the event block

Creates a counterparty row on an **existing** corporate event. If the company is not in DB, Xano can create/link it from `company_name` when `company_id` is `0`.

### Primary endpoint

**`POST $XANO/api:8Bv5PK4I/create_counterparty`**

**Legacy JS:** `createCounterpartyInDb()` — triggered by **🚀 Add to DB** on counterparty header or **🚀 Create Counterparty** in expanded form.

**Required:** `corporate_event_id` must already exist (see §5 for quick event create).

**Body:**

```json
{
  "corporate_event_id": 999,
  "company_id": 0,
  "company_name": "Counterparty Ltd",
  "counterparty_type_id": 17,
  "company_url": "https://counterparty.com",
  "press_release_url": "https://example.com/announcement",
  "linkedin_url": "https://linkedin.com/company/counterparty"
}
```

- `company_id`: use known ID from lookup, or `0` to let Xano create/resolve by name.
- `counterparty_type_id`: from catalog `GET .../counterparty_roles` (legacy alias: `counterparty_types`).

**Example:**

```bash
curl -s -X POST "$XANO/api:8Bv5PK4I/create_counterparty" \
  -H "Content-Type: application/json" \
  -d '{
    "corporate_event_id": 999,
    "company_id": 0,
    "company_name": "Counterparty Ltd",
    "counterparty_type_id": 17,
    "company_url": "https://counterparty.com",
    "press_release_url": "https://example.com/announcement"
  }'
# → { "id": 2528, ... } or { "counterparty_id": 2528, ... }
```

### Pre-flight lookups

**Check if counterparty company already exists** (to pass `company_id` instead of `0`):

```bash
# FastAPI proxy (CMS + main server)
curl -s "$APP/counterparty_company_lookup?company_name=Counterparty%20Ltd"

# Direct Xano
curl -s "$XANO/api:8Bv5PK4I/check_counterpaty?company_name=Counterparty%20Ltd&linkedin_url="
```

**Resolve event ID** (if not stored on card):

```bash
curl -s "$XANO/api:8Bv5PK4I/query_existing_corporate_event?description=Event%20title%20here"
```

**Counterparty role catalog:**

```bash
curl -s "$XANO/api:8Bv5PK4I/counterparty_roles"
```

### Optional: inline “new counterparty” form

**Legacy JS:** `showNewCounterpartyForm()` — same `POST create_counterparty`, optionally chains individual create + assign (§3).

---

## 3. Assign individual to an existing record

Links an **existing** individual (already in DB) to a counterparty. Does not create the person.

### Lookup existing individual

**Option A — by LinkedIn + name (primary in legacy UI):**

```bash
curl -s "$XANO/api:8Bv5PK4I/individuals/get_by_linkedin?linkedin_url=https://linkedin.com/in/jane&name=Jane%20Doe"
```

**Option B — search endpoint:**

```bash
curl -s "$XANO/api:8Bv5PK4I/search_individual?name=Jane%20Doe&linkedin_url=https://linkedin.com/in/jane"
# → { "exists": true, "individual_id": 57 }
```

### Assign to counterparty

**`POST $XANO/api:8Bv5PK4I/assign_individual_to_counterparty/{counterparty_id}`**

**Legacy JS:** `assignIndividualToCounterparty()` — **🔗 Assign** button on counterparty key-people cards.

**Body:**

```json
{
  "counterparty_id": 2528,
  "individual_id": 57
}
```

**Example:**

```bash
curl -s -X POST "$XANO/api:8Bv5PK4I/assign_individual_to_counterparty/2528" \
  -H "Content-Type: application/json" \
  -d '{ "counterparty_id": 2528, "individual_id": 57 }'
# → { "success": true, "already_assigned": false }
```

### Typical flow (legacy)

1. User clicks **🗄️ Lookup** on person row → `GET individuals/get_by_linkedin` → stores `individual_id` on card.
2. Counterparty must exist → `counterparty_id` from `create_counterparty` response or card `dataset.counterpartyId`.
3. User clicks **🔗 Assign** → `POST assign_individual_to_counterparty/{id}`.

**Note:** If individual is created *after* counterparty, legacy auto-calls assign when both IDs are available. If individual is created *before* counterparty, IDs are queued and flushed after `create_counterparty` succeeds.

---

## 4. Enrich counterparty

Legacy **✨ Enrich** on a counterparty card does **not** call a single “enrich counterparty” API. It opens a new analyze tab pre-filled with the counterparty website, then uses search/LLM helpers to fill company fields.

### Step 1 — Open analyze for counterparty website

Legacy behavior:

```
GET $APP/?query={website_url}   # opens in new tab
```

No dedicated API; the analyze page runs `POST /analyze` (main `server.py` only — **not** in `cms_server.py` today).

### Step 2 — Full company analyze (main server)

**`POST $APP/analyze`**

```bash
curl -s -X POST "$APP/analyze" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "https://counterparty.com",
    "options": {
      "include_events": true,
      "include_management": true
    }
  }'
```

Returns AI overview/events/management + existing DB hydration if company URL matches.

### Step 3 — Field-level enrichment helpers (FastAPI)

Use these to recover LinkedIn, HQ, etc. before saving back to Xano:

| Purpose | Endpoint |
|---------|----------|
| Company LinkedIn URL | `POST $APP/api/search_company_linkedin` |
| Company HQ | `POST $APP/api/search_company_headquarters` |
| Individual LinkedIn | `POST $APP/api/search_individual_linkedin` |
| Individual location | `POST $APP/api/search_individual_location` |

**Example — find LinkedIn for counterparty:**

```bash
curl -s -X POST "$APP/api/search_company_linkedin" \
  -H "Content-Type: application/json" \
  -d '{
    "company": "Counterparty Ltd",
    "website": "https://counterparty.com",
    "old_linkedin_url": ""
  }'
```

**Example — find HQ:**

```bash
curl -s -X POST "$APP/api/search_company_headquarters" \
  -H "Content-Type: application/json" \
  -d '{
    "company": "Counterparty Ltd",
    "website": "https://counterparty.com",
    "city": "",
    "country": ""
  }'
```

### Step 4 — Persist enriched data

**If counterparty company is new (not in DB):**

```bash
curl -s -X POST "$XANO/api:8Bv5PK4I/post_company_overview" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Counterparty Ltd",
    "website": "https://counterparty.com",
    "linkedin": "https://linkedin.com/company/counterparty",
    "description": "...",
    "locations_id": 999,
    "ownership_type_id": 2,
    "primary_business_focus_id": [74],
    "sectors_id": [1]
  }'
```

**If counterparty row already exists:**

```bash
curl -s -X PATCH "$XANO/api:8Bv5PK4I/edit_counterparty/2528" \
  -H "Content-Type: application/json" \
  -d '{
    "counterparty_id": 2528,
    "updates": {
      "company_url": "https://counterparty.com",
      "press_release_url": "https://..."
    }
  }'
```

**Check existence before enrich button is shown:**

```bash
curl -s "$APP/counterparty_company_lookup?company_name=Counterparty%20Ltd"
# found → hide Enrich; not found + has website → show Enrich
```

---

## 5. Save event / individual without opening the full form

Quick-create from AI cards (header buttons), without expanding the full edit sheet.

### 5a. Save event from AI event card

**`POST $XANO/api:8Bv5PK4I/create_corporate_event`**

**Legacy JS:** `addEventToDb()` — **➕ Add to DB** on event card. Reads current inline inputs if present, else AI object fields.

**Body** (built by `buildCreateCorporateEventPayload()`):

```json
{
  "company_id": 123,
  "description": "Company A acquired Company B",
  "long_description": "Full text...",
  "announcement_date": "2025-01-15",
  "closed_date": "",
  "deal_type": "Acquisition",
  "deal_status": "Completed",
  "source_url": "https://...",
  "investment_data": {
    "investment_amount_m": 200,
    "currency_id": 15,
    "Funding_stage": "Series A",
    "investment_amount_source": "https://..."
  },
  "deal_terms_data": {
    "deal_terms": "Cash and stock",
    "deal_terms_source": "https://..."
  },
  "ev_data": {
    "enterprise_value_m": "250",
    "ev_band": "$101-250m",
    "EV_source_type": "Public",
    "ev_source": "https://..."
  },
  "True_EV_and_Revs_or_EBITDA_disclosed": false
}
```

**Example — minimal event create:**

```bash
curl -s -X POST "$XANO/api:8Bv5PK4I/create_corporate_event" \
  -H "Content-Type: application/json" \
  -d '{
    "company_id": 123,
    "description": "Company A acquired Company B",
    "announcement_date": "2025-01-15",
    "deal_type": "Acquisition",
    "deal_status": "Completed",
    "source_url": "https://example.com/press-release"
  }'
# → { "id": 999, ... }
```

**Pre-requisite:** `company_id` must exist (`GET .../get_company_by_url?website_url=...` or from analyze pre-check).

**Post-create refresh (legacy):**

```bash
curl -s "$XANO/api:8Bv5PK4I/company_events?company_id=123&_t=$(date +%s)"
# fallback single-event hydrate:
curl -s "$XANO/api:8Bv5PK4I/corporate_event?corporate_events_id=999"
```

**Optional — smart-fill before save (main server, not CMS):**

```bash
curl -s -X POST "$APP/smart_enrich_event" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com/press-release",
    "event": { "title": "hint", "company": "Acme" }
  }'
```

---

### 5b. Save individual from AI management card

**`POST $XANO/api:8Bv5PK4I/create_individual`**

**Legacy JS:** `addIndividualToDb()` — **➕ Add** on executive card (no form expand required).

**Body:**

```json
{
  "name": "Jane Doe",
  "status": "Current",
  "location_text": "London, United Kingdom",
  "bio": "...",
  "linkedin_url": "https://linkedin.com/in/janedoe",
  "linkedin_URL": "https://linkedin.com/in/janedoe",
  "current_employer_url": "https://...",
  "company_id": 123,
  "counterparty_id": 0,
  "advisor_id": 0,
  "location_id": 999,
  "job_title_ids": [12, 34]
}
```

**Example:**

```bash
# Resolve job title + location first (optional)
curl -s "$XANO/api:8Bv5PK4I/job_title_lookup?job_title=CFO"
curl -s "$XANO/api:8Bv5PK4I/get_location?city=London&state=&country=United%20Kingdom"

curl -s -X POST "$XANO/api:8Bv5PK4I/create_individual" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Jane Doe",
    "status": "Current",
    "linkedin_url": "https://linkedin.com/in/janedoe",
    "company_id": 123,
    "location_id": 999,
    "job_title_ids": [12]
  }'
# → { "id": 57, ... }
```

**Counterparty context** (create from event block person row): pass `counterparty_id` and counterparty's `company_id` from `check_counterpaty` lookup.

---

## Quick reference — endpoint by feature

| Feature | Method | Full path |
|---------|--------|-----------|
| 💾 Company field save | `PATCH` | `$XANO/api:8Bv5PK4I/edit_company/{company_id}` |
| 💾 Event field save | `PATCH` | `$XANO/api:8Bv5PK4I/edit_corporate_event/{event_id}` |
| 💾 Individual field save | `PATCH` | `$XANO/api:8Bv5PK4I/update_individual/{role_id}` |
| 💾 Counterparty field save | `PATCH` | `$XANO/api:8Bv5PK4I/edit_counterparty/{counterparty_id}` |
| Create counterparty from event | `POST` | `$XANO/api:8Bv5PK4I/create_counterparty` |
| Assign individual → counterparty | `POST` | `$XANO/api:8Bv5PK4I/assign_individual_to_counterparty/{counterparty_id}` |
| Lookup individual | `GET` | `$XANO/api:8Bv5PK4I/individuals/get_by_linkedin` |
| Search individual | `GET` | `$XANO/api:8Bv5PK4I/search_individual` |
| Check counterparty company | `GET` | `$APP/counterparty_company_lookup?company_name=...` |
| Enrich (analyze) | `POST` | `$APP/analyze` |
| Enrich LinkedIn/HQ helpers | `POST` | `$APP/api/search_company_linkedin`, `$APP/api/search_company_headquarters` |
| Save event (no full form) | `POST` | `$XANO/api:8Bv5PK4I/create_corporate_event` |
| Save individual (no full form) | `POST` | `$XANO/api:8Bv5PK4I/create_individual` |
| Resolve event ID | `GET` | `$XANO/api:8Bv5PK4I/query_existing_corporate_event?description=...` |

---

## CMS vs main server gap

The **CMS export** (`search-engine-v2-export/cms_server.py`) currently exposes:

- `GET /counterparty_company_lookup`
- `GET /companies_search`
- `GET /investors_search`
- `POST /investors_create`
- `POST /refresh_db`

It does **not** yet proxy write endpoints or analyze/enrichment routes. The new analyze UI can either:

1. Call Xano directly (same as legacy), or
2. Add FastAPI proxies for `create_corporate_event`, `create_counterparty`, `assign_individual_to_counterparty`, etc., and mount `/analyze` + search helpers from main `server.py`.

Legacy mapping reference: `search-engine-v2-export/docs/DATA_MAPPING.json`.
