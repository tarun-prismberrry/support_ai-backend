# Multi-Tenant B2B Customer Support AI — Shared Team Contract (v3.1 Locked)
**Maintainer:** Tarun Saini (Backend & Database)  
**Stakeholders:** Pulkit Singla (MCP), Akshit Chandel (RAG), Shashank Pathania (LangGraph)

> **v3.1 Architecture Rule (Zero Direct DB SQL for Business Tables):**  
> `agentic-backend` is the sole owner of the PostgreSQL `support_ai_db` (`public` schema) and connects as non-superuser `app_user` with `FORCE ROW LEVEL SECURITY` enabled. Both **MCP (`cp-mcp_service`)** and **RAG (`cp-rag_service`)** MUST integrate exclusively via authenticated REST calls (`Authorization: Bearer <token>`) and NEVER connect directly to `public` tables as `postgres:postgres`. **LangGraph (`cp-agent_orchestrator`)** accesses only its dedicated `orchestrator_db` (`orchestrator` schema) via `orchestrator_user` for state checkpoints.

---

## 1. Fixed Test Identities & Deterministic UUIDs

All unit tests, local mocks, and integration suites across all 4 repositories MUST use these deterministic identities:

| Identity | User ID (`sub`) | Customer ID | Org ID | Org Name | Seeded Role | Email |
|---|---|---|---|---|---|---|
| **Alice** | `aaaaaaa1-1111-1111-1111-111111111111` | `null` | `11111111-1111-1111-1111-111111111111` | Org A | `Org_Admin` | `alice@orga.com` |
| **Bob** | `bbbbbbb1-1111-1111-1111-111111111111` | `null` | `11111111-1111-1111-1111-111111111111` | Org A | `Support_Agent` | `bob@orga.com` |
| **Charlie** | `ccccccc1-1111-1111-1111-111111111111` | `ccccccc2-2222-2222-2222-222222222222` | `11111111-1111-1111-1111-111111111111` | Org A | `End_Customer` | `charlie@customer.com` |
| **Dave** | `ddddddd2-2222-2222-2222-222222222222` | `null` | `22222222-2222-2222-2222-222222222222` | Org B | `Org_Admin` | `dave@orgb.com` |
| **Eve** | `eeeeeee1-1111-1111-1111-111111111111` | `eeeeeee2-2222-2222-2222-222222222222` | `22222222-2222-2222-2222-222222222222` | Org B | `End_Customer` | `eve@customer-b.com` |

---

## 2. JWT Authentication, Lean Token & User Context Flow

### A. Environment Configuration & Algorithm Pinning
- **Signing Key:** Environment variable `JWT_SECRET_KEY` in all 4 services.
- **Pinned Algorithm:** Every service must strictly pin `algorithms=["HS256"]` when calling `jwt.decode()` to prevent algorithm confusion attacks.
- **Header Propagation:** Downstream services forward the token in HTTP `Authorization: Bearer <token>` headers. Raw tokens must NEVER be injected into LLM prompts or stored in conversation state.

### B. Lean JWT Claims Structure
To guarantee instant permission revocation and support custom roles per company, `role`, `org_id`, and `permissions` are NOT baked into the token. The token is a **Lean Token**:
```json
{
  "sub": "aaaaaaa1-1111-1111-1111-111111111111",
  "user_id": "aaaaaaa1-1111-1111-1111-111111111111",
  "exp": 1893456000,
  "iat": 1732440000,
  "iss": "support-ai-backend",
  "aud": "support-ai-services"
}
```

### C. User Context Resolution (`GET /api/v1/auth/me`)
1. **Flow:** LangGraph calls `GET /api/v1/auth/me` once at the start of a user session.
2. **Caching & Instant Revocation:** Backend caches resolved identity in Redis (`cache:user:{user_id}`, TTL 5 minutes). When an administrator edits a role or permissions via `/api/v1/roles`, the backend immediately deletes affected Redis keys, providing zero-lag permission updates.
3. **Disabled Users:** If `users.is_active = FALSE`, `/auth/me` returns `401 UNAUTHORIZED` (`"Account is disabled"`).
4. **Response Schema:**
```json
{
  "id": "aaaaaaa1-1111-1111-1111-111111111111",
  "user_id": "aaaaaaa1-1111-1111-1111-111111111111",
  "email": "alice@orga.com",
  "full_name": "Alice Admin",
  "org_id": "11111111-1111-1111-1111-111111111111",
  "customer_id": null,
  "role": "Org_Admin",
  "permissions": ["*"],
  "authorized_kb_tiers": ["public", "internal_staff", "admin_only"]
}
```

---

## 3. Standardized Error Response & Service Availability

### A. Error Envelope
All endpoints and MCP tools return this JSON envelope on HTTP 4xx/5xx:
```json
{
  "error": {
    "code": "FORBIDDEN",
    "message": "Only Org_Admin users can execute refunds.",
    "details": null
  }
}
```

### B. Standard Error Codes
- `UNAUTHORIZED` (HTTP 401): Missing, invalid, expired JWT, or disabled user.
- `FORBIDDEN` (HTTP 403): Authenticated, but lacking permission.
- `NOT_FOUND` (HTTP 404): Resource missing OR cross-tenant query (`org_id` mismatch).
- `VALIDATION_ERROR` (HTTP 422): Malformed JSON, missing fields, or invalid types.
- `CONFLICT` (HTTP 409): Duplicate operation or invalid status transition.
- `SERVICE_UNAVAILABLE` (HTTP 503): Database or downstream service unreachable.

### C. Liveness vs. Readiness Probes
- **`GET /health/live`**: Process liveness check (`{"status": "alive"}`).
- **`GET /health/ready`**: Dependency readiness check (verifies database pool & Redis). Returns `200 OK` (`{"status": "ready"}`) or `503 SERVICE_UNAVAILABLE`.

---

## 4. Dynamic RBAC & Canonical Permission Catalog

### A. Canonical Permission Catalog
Code authorization checks **permissions, never role names**:
- `ticket.read:own` / `ticket.read:org`
- `ticket.write:own` / `ticket.write:org`
- `ticket.status:update`
- `ticket.note:read` / `ticket.note:write`
- `refund.issue`
- `kb.read:public` / `kb.read:internal_staff` / `kb.read:admin_only`
- `role.manage`
- `*` (Full administrative wildcard)

### B. Dynamic RBAC Relational Schema (3NF)

Dynamic RBAC is implemented using a normalized 3-table architecture:
1. `permissions`: Canonical catalog of system actions.
2. `roles`: Dynamic roles defined per organization tenant.
3. `role_permissions`: Composite primary key junction table mapping Many-to-Many assignments.

```sql
-- 1. Canonical Permissions Catalog
CREATE TABLE permissions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(128) NOT NULL,
    category VARCHAR(32) NOT NULL,
    description TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX ix_permissions_category ON permissions (category);

-- 2. Dynamic Roles Scoped to Tenant
CREATE TABLE roles (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    name VARCHAR(64) NOT NULL,
    description TEXT NULL,
    is_system BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_org_role_name UNIQUE (org_id, name)
);

-- 3. Role-Permission Junction Table (M:N)
CREATE TABLE role_permissions (
    role_id UUID NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    permission_id UUID NOT NULL REFERENCES permissions(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (role_id, permission_id)
);
```

### C. Onboarding & Seeding Rules
1. **Production:** When a company is onboarded, exactly ONE initial `super-admin` role is created (`is_system = TRUE`) and linked to the `*` wildcard permission in `role_permissions`. The account owner can create, edit, or delete custom roles and assign/revoke permission mappings.
2. **Local Development / Testing:** Default test roles (`Org_Admin`, `Support_Agent`, `End_Customer`) are seeded per organization and mapped to canonical permissions in `role_permissions` for test automation.

---

## 5. Akshit (RAG) — REST-Delegated Vector Store & `retrieve_kb` Tool

**Owned Table:** `knowledge_base_articles` (managed solely by `agentic-backend` with `FORCE ROW LEVEL SECURITY` via `app_user`).
- **Vector Specification:** `sentence-transformers/all-MiniLM-L6-v2`, **384** dimensions, unit-normalized vectors, exact cosine distance (`<=>`) for MVP corpus (`HNSW`/`IVFFlat` and `tsvector` FTS deferred until evaluation corpus scales).
- **Transport Rule (REST-Only Delegation):** `cp-rag_service` MUST NOT open direct SQL connections (`postgres:postgres`) to `knowledge_base_articles`. All ingestion and retrieval pass through `agentic-backend` with `Authorization: Bearer <token>`:
  - **Ingestion:** `POST /api/v1/kb` (single chunk) or `POST /api/v1/kb/batch` (atomic 1–100 chunks per call; requires `role.manage` or `*`).
  - **Retrieval (`retrieve_kb`):** RAG embeds the user query string into a 384-dim vector and calls `POST /api/v1/kb/search`.
  - **Optional Reranking:** Any neural cross-encoder reranking runs in-process inside `cp-rag_service` (behind a config toggle) over the candidate chunks returned by `POST /api/v1/kb/search`.

### REST Contract: `POST /api/v1/kb/search` (`retrieve_kb`)
- **Request Body:**
  ```json
  {
    "query": null,
    "query_embedding": [0.012, -0.044, "... (384 floats)"],
    "access_level": null,
    "limit": 5,
    "min_similarity": null,
    "sibling_window": 0
  }
  ```
  - **Pure Vector Baseline (Recommended Default):** Pass `query_embedding` and omit `query` (`null`).
  - **Optional `ILIKE` / Hybrid Filter:** Passing `query` without `query_embedding` runs keyword-only fallback; passing both applies `ILIKE` filtering prior to cosine ranking.
  - **`min_similarity` (Optional, default `null`):** Float in `[0.0, 1.0]` filtering `(1.0 - cosine_distance) >= min_similarity`. Requires `query_embedding`.
  - **`sibling_window` (Optional, default `0`, max `3`):** Expands each primary hit with `[chunk_index - w, chunk_index + w]` from the same `document_id` while strictly preserving `org_id` RLS and `authorized_kb_tiers`.
- **Response (`200 OK`):**
  ```json
  {
    "results": [
      {
        "id": "uuid",
        "document_id": "uuid",
        "chunk_index": 14,
        "title": "Refund Policy SOP",
        "content": "Refunds above $100 require supervisor approval within 3 business days...",
        "access_level": "internal_staff",
        "similarity_score": 0.892,
        "is_sibling": false
      }
    ]
  }
  ```
- **Security Rule:** Backend enforces PostgreSQL RLS (`app.current_org_id`) and filters `WHERE org_id = caller.org_id AND access_level IN authorized_kb_tiers` (resolved from `GET /api/v1/auth/me`). Requests explicitly naming an unauthorized `access_level` return `403 FORBIDDEN`.

---

## 6. Pulkit & Shashank — The 6 Canonical MCP Tools (REST-Only Delegation)

All MCP tools in `cp-mcp_service` delegate to `agentic-backend` over HTTP using the caller's `Authorization: Bearer <token>` header (never direct SQL).

### 1. `get_ticket_details`
- **REST Endpoint:** `GET /api/v1/tickets/{ticket_id}` (and `GET /api/v1/tickets/{ticket_id}/messages` for dialogue history).
- **Permissions:** Staff with `ticket.read:org` sees any org ticket. Customer with `ticket.read:own` sees only own tickets (`customer_id` match). Cross-tenant returns `404 NOT_FOUND`.

### 2. `search_tickets`
- **REST Endpoint:** `GET /api/v1/tickets?query=&status=&priority=&category=&limit=10&offset=0`
- **Search Scope:** Case-insensitive substring search matching `title` and `description` via PostgreSQL `ILIKE`, plus optional `status`, `priority`, and `category` filters.

### 3. `create_ticket`
- **REST Endpoint:** `POST /api/v1/tickets`
- **Inputs:** `title: str`, `description: str`, `category: str`, `priority: Optional[str] = "medium"`, `channel: Optional[str] = "web"`, `product_name: Optional[str] = None`, `customer_id: Optional[UUID] = None`
- **Output:** Newly created `Ticket` object (`201 Created`, status: `"open"`).
- **Rules:**
  - Customer caller: `customer_id` bound automatically from JWT; argument ignored.
  - Staff caller: requires `ticket.write:org`; `customer_id` is required (`422` if omitted) and validated against staff `org_id` (invalid/cross-tenant returns `404 NOT_FOUND`).

### 4. `update_ticket_status`
- **REST Endpoint:** `PATCH /api/v1/tickets/{ticket_id}/status`
- **Inputs:** `status: str` (`open | in_progress | resolved | closed`), `resolution: Optional[str] = None`
- **Permissions & Lifecycle Rules:**
  - Staff with `ticket.status:update`: `open` -> `in_progress | resolved | closed`, `in_progress` -> `resolved | closed | open`, `resolved` -> `closed | in_progress`, `closed` -> `in_progress`. Invalid transitions return `409 CONFLICT`.
  - Customer: **Allowed ONLY if** updating own ticket from `resolved` -> `closed`. All other transitions return `403 FORBIDDEN`.

### 5. `add_internal_note`
- **REST Endpoint:** `POST /api/v1/tickets/{ticket_id}/notes`
- **Inputs:** `note: str`
- **Output (`201 Created`):**
  ```json
  {
    "id": "uuid",
    "ticket_id": "uuid",
    "org_id": "uuid",
    "author_id": "uuid",
    "note": "string",
    "created_at": "ISO-8601 string"
  }
  ```
- **Permissions:** Staff with `ticket.note:write`. Customer -> `403 FORBIDDEN`.

### 6. `issue_refund` & Complete HITL Workflow
- **REST Endpoints:**
  - Pre-Approval (Admin): `POST /api/v1/invoices/{invoice_id}/approve-refund` (`{"amount": "250.00"}`) -> returns `{invoice_id, amount, approval_token, expires_at}`.
  - Refund Execution: `POST /api/v1/invoices/{invoice_id}/refund` (`amount`, `reason`, `idempotency_key`, optional `approval_token`).
- **HITL Approval Workflow (Amount > 100.00):**
  1. LangGraph detects `amount > 100.00` (or backend rejects missing `approval_token` with `400 BAD_REQUEST` / `code: "REQUIRES_APPROVAL"`) and interrupts execution.
  2. Alice (`Org_Admin`) reviews and approves via `POST /api/v1/invoices/{invoice_id}/approve-refund`.
  3. Backend verifies Alice has `refund.issue` permission and returns a signed single-use HMAC token:
     `{expires_at}.{alice_user_id}.{HMAC_SHA256(JWT_SECRET_KEY, f"{invoice_id}:{amount}:{org_id}:{alice_user_id}:{expires_at}")}` (TTL: 15 minutes).
  4. LangGraph resumes and calls `POST /api/v1/invoices/{invoice_id}/refund` with `approval_token`.
- **Backend Defense-in-Depth Checks:**
  1. Idempotency Check FIRST (Redis + `audit_logs`): If `idempotency_key` already executed, return cached refund response with `200 OK`.
  2. Permission: Caller must have `refund.issue`.
  3. If `amount > 100.00`: Verify `approval_token` signature, expiry (< 15 min), and single-use consumption in `audit_logs` (invalid/expired/replayed returns `403 FORBIDDEN`).
  4. Amount check: `amount > 0.00` and `<= remaining unrefunded balance` (`400 BAD_REQUEST` otherwise).
  5. Atomic Transaction: Lock invoice (`SELECT ... FOR UPDATE`), update `refunded_amount`/`status`, and record in `audit_logs`.

---

## 7. Kaggle Dataset & External Support Data Mapping

When seeding or ingesting the Kaggle Customer Support Ticket Dataset:

| Kaggle Dataset Column | Database Table | Column Name & Type | Mapping / Engineering Notes |
|---|---|---|---|
| **Ticket ID** | `tickets` | `id UUID` | Deterministic generation: `uuid.uuid5(uuid.NAMESPACE_DNS, f"ticket-{kaggle_id}")` |
| **Ticket Subject** | `tickets` | `title VARCHAR(255)` | Direct semantic mapping |
| **Ticket Description** | `tickets` | `description TEXT` | Direct semantic mapping |
| **Ticket Type / Category** | `tickets` | `category VARCHAR(64)` | Normalized to canonical categories |
| **Ticket Status** | `tickets` | `status VARCHAR(32)` | Normalized to `open`, `in_progress`, `resolved`, `closed` |
| **Ticket Priority** | `tickets` | `priority VARCHAR(32)` | Normalized to `low`, `medium`, `high`, `urgent` |
| **Ticket Channel** | `tickets` | `channel VARCHAR(32)` | `'chat'`, `'email'`, `'web'`, `'phone'` |
| **Resolution** | `tickets` | `resolution TEXT` | Nullable resolution summary |
| **Customer Satisfaction Rating**| `tickets` | `csat_rating INTEGER` | Integer 1 to 5 (nullable) |
| **First Response Time** | `tickets` | `first_response_at TIMESTAMPTZ` | Timestamp: `created_at + timedelta(minutes=first_response_mins)` |
| **Time to Resolution** | `tickets` | `resolved_at TIMESTAMPTZ` | Timestamp: `created_at + timedelta(minutes=resolution_mins)` |
| **Customer Name** | `customers` | `full_name VARCHAR(255)` | Customer account profile |
| **Customer Email** | `customers` | `email VARCHAR(255)` | Customer account profile |
| **Customer Age** | `customers` | `age INTEGER` | Nullable demographic field / `metadata JSONB` |
| **Customer Gender** | `customers` | `gender VARCHAR(32)` | Nullable demographic field / `metadata JSONB` |
| **Product Purchased** | `invoices` & `tickets` | `product_name VARCHAR(255)` | Billed product / ticket context |
| **Date of Purchase** | `invoices` | `created_at TIMESTAMPTZ` | Invoice transaction timestamp |

---

## 8. Cross-Tenant Security & Negative Test Matrix

To guarantee tenant isolation and RBAC before Week 3 integration, the test suite verifies:

| Test Case | Actor | Action | Expected Result |
|---|---|---|---|
| **Cross-Tenant Ticket Access** | Alice (Org A) | `GET /tickets/{dave_ticket_id}` | `404 NOT_FOUND` |
| **Cross-Tenant KB Query** | Dave (Org B) | `retrieve_kb(query)` | Returns Org B docs only (Org A = 0) |
| **Staff Privilege Escalation** | Bob (Agent) | `issue_refund(...)` | `403 FORBIDDEN` |
| **Customer Reading Notes** | Charlie (Customer) | `GET /tickets/{id}/notes` | `403 FORBIDDEN` |
| **Customer Closing Other's Ticket** | Charlie | `update_ticket_status(other_id, "closed")` | `404 NOT_FOUND` |
| **Customer Reopening Ticket** | Charlie | `update_ticket_status(own_id, "in_progress")` | `403 FORBIDDEN` |
| **Unapproved Refund > $100** | Alice / Bob | `POST /api/v1/invoices/{id}/refund` (no approval) | `400 BAD_REQUEST` (`REQUIRES_APPROVAL`) |
| **Tampered / Replayed Approval** | Alice (Admin) | Reusing approval token on same/different invoice | `403 FORBIDDEN` |
