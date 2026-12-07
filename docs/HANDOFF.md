# Microservice Handoff & Integration Runbook

**Service**: Multi-Tenant B2B Customer Support AI — Backend & Database  
**Author**: Tarun Saini (Backend & Database)  
**Status**: Production Ready & Fully Tested (61/61 Integration, RBAC & RLS Tests Passing, Runtime `app_user` RLS Enforced)  
**Base URL**: `http://localhost:8000/api/v1`  
**Swagger / OpenAPI**: `http://localhost:8000/docs` | `http://localhost:8000/redoc` | `http://localhost:8000/openapi.json` (static export: `docs/openapi.json`)  
**Database Host (Backend-Owned `public` Schema)**: `localhost:5432` (`support_ai_db`)  
**Redis Host**: `localhost:6379`  

> **Integration Rule (v3.1):** MCP (`cp-mcp_service`) and RAG (`cp-rag_service`) MUST integrate solely through the REST APIs below using `Authorization: Bearer <token>`. Do **not** connect directly to PostgreSQL `public` tables as `postgres:postgres`. Only LangGraph (`cp-agent_orchestrator`) connects directly to PostgreSQL — and strictly to its dedicated `orchestrator_db` (`orchestrator` schema) as `orchestrator_user`.

---

## 1. Quickstart: Running the Infrastructure & Service

### Option A: Local Virtualenv Development
```bash
# 1. Start Database & Redis
docker compose up -d postgres redis

# 2. Run Database Migrations
alembic upgrade head

# 3. Seed Realistic Multi-Tenant Data (CONTRACTS.md §1 & §7)
python -m app.scripts.seed

# 4. Start FastAPI Application
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Option B: Full Containerized Stack
```bash
docker compose up --build -d
```
The backend automatically waits for Postgres & Redis healthchecks, applies Alembic migrations via `docker/entrypoint.sh`, and starts Uvicorn.

### Health Probes & OpenAPI Docs (CONTRACTS.md §3.C)
* **Liveness Probe**: `GET http://localhost:8000/health/live` -> `{"status": "alive"}`
* **Readiness Probe**: `GET http://localhost:8000/health/ready` -> `{"status": "ready"}` (verifies DB & Redis sockets)
* **Swagger UI**: `GET http://localhost:8000/docs` (interactive API explorer for `/api/v1/*`)
* **ReDoc**: `GET http://localhost:8000/redoc`
* **OpenAPI 3.1 JSON**: `GET http://localhost:8000/openapi.json` (versioned static spec in `docs/openapi.json`)

---

## 2. Fixed Test Personas & Authentication (CONTRACTS.md §1 & §2)

All users share the default seeded password: `Password123!`

| Persona | Email | Organization | Org ID | Role & Scope |
|---|---|---|---|---|
| **Alice** | `alice@orga.com` | Org A (Alpha Corp) | `11111111-1111-1111-1111-111111111111` | Admin (`*` wildcard) |
| **Bob** | `bob@orga.com` | Org A (Alpha Corp) | `11111111-1111-1111-1111-111111111111` | Support Agent (`ticket.*`, `ticket.note:*`) |
| **Charlie** | `charlie@customer.com` | Org A (Alpha Corp) | `11111111-1111-1111-1111-111111111111` | Customer (`ticket.*:own`, `kb.read:public`) |
| **Dave** | `dave@orgb.com` | Org B (Beta LLC) | `22222222-2222-2222-2222-222222222222` | Org B Admin (Cross-tenant barrier) |
| **Eve** | `eve@customer-b.com` | Org B (Beta LLC) | `22222222-2222-2222-2222-222222222222` | Org B Customer (Cross-tenant barrier) |

### Obtaining JWT Tokens
```bash
curl -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "bob@orga.com", "password": "Password123!"}'
```
**Response:**
```json
{
  "access_token": "eyJhbGciOi...",
  "token_type": "bearer",
  "expires_in": 3600
}
```

### Inspecting Authenticated Identity & Permissions
Pass the token in the `Authorization: Bearer <token>` header:
```bash
curl -X GET http://localhost:8000/api/v1/auth/me \
  -H "Authorization: Bearer <token>"
```
**Response:**
```json
{
  "id": "bbbbbbb1-1111-1111-1111-111111111111",
  "user_id": "bbbbbbb1-1111-1111-1111-111111111111",
  "email": "bob@orga.com",
  "full_name": "Bob Agent",
  "org_id": "11111111-1111-1111-1111-111111111111",
  "customer_id": null,
  "role": "Support_Agent",
  "permissions": [
    "ticket.read:org",
    "ticket.write:org",
    "ticket.status:update",
    "ticket.note:read",
    "ticket.note:write",
    "refund.issue",
    "kb.read:public",
    "kb.read:internal_staff"
  ],
  "authorized_kb_tiers": [
    "public",
    "internal_staff"
  ]
}
```

---

## 3. Pulkit Singla — MCP Tools Integration Runbook (REST-Only Delegation)

All 6 canonical MCP tools map directly to REST endpoints under `/api/v1/` with `Authorization: Bearer <token>`.

### Tool 1: `get_customer_invoices` (Supporting Billing Lookup)
* **Route**: `GET /api/v1/invoices`
* **Auth**: Bearer token (Customer Charlie sees own invoices; Staff Bob sees all Org A invoices).
* **Sample Request**:
  ```bash
  curl -X GET http://localhost:8000/api/v1/invoices \
    -H "Authorization: Bearer <token>"
  ```
* **Sample Response**:
  ```json
  [
    {
      "id": "769a2504-7c6c-5950-88f9-6382cfeafd12",
      "org_id": "11111111-1111-1111-1111-111111111111",
      "customer_id": "ccccccc2-2222-2222-2222-222222222222",
      "ticket_id": "c1111111-1111-1111-1111-111111111111",
      "product_name": "Enterprise Cloud Suite",
      "amount": "250.00",
      "currency": "USD",
      "status": "paid",
      "refunded_amount": "0.00",
      "created_at": "2026-11-20T10:00:00Z",
      "updated_at": "2026-11-20T10:00:00Z"
    }
  ]
  ```

---

### Tool 2: `issue_refund` (and HITL Approval Workflow)
* **Pre-Approval Route (Admin)**: `POST /api/v1/invoices/{invoice_id}/approve-refund`
* **Execution Route**: `POST /api/v1/invoices/{invoice_id}/refund`
* **Rules**:
  * **Refund <= $100.00**: Directly issued without supervisor approval (`idempotency_key` required).
  * **Refund > $100.00**: Requires a signed single-use `approval_token` from `POST /api/v1/invoices/{invoice_id}/approve-refund`.

#### Unapproved Refund > $100 (Triggers HITL Escalation)
```bash
curl -X POST http://localhost:8000/api/v1/invoices/769a2504-7c6c-5950-88f9-6382cfeafd12/refund \
  -H "Authorization: Bearer <bob_token>" \
  -H "Content-Type: application/json" \
  -d '{
    "amount": "250.00",
    "reason": "Customer billing dispute",
    "idempotency_key": "refund-req-20261202-001"
  }'
```
**HTTP Status: `400 Bad Request`**
```json
{
  "error": {
    "code": "REQUIRES_APPROVAL",
    "message": "Refund amount $250.00 exceeds threshold $100.00 and requires an admin approval token",
    "details": null
  }
}
```

#### Step 1 — Supervisor Pre-Approval (Admin Alice)
```bash
curl -X POST http://localhost:8000/api/v1/invoices/769a2504-7c6c-5950-88f9-6382cfeafd12/approve-refund \
  -H "Authorization: Bearer <alice_token>" \
  -H "Content-Type: application/json" \
  -d '{"amount": "250.00"}'
```
**HTTP Status: `200 OK`**
```json
{
  "invoice_id": "769a2504-7c6c-5950-88f9-6382cfeafd12",
  "amount": "250.00",
  "approval_token": "1733142000.aaaaaaa1-1111-1111-1111-111111111111.<hmac_hex>",
  "expires_at": 1733142000
}
```

#### Step 2 — Resume & Execute Refund
```bash
curl -X POST http://localhost:8000/api/v1/invoices/769a2504-7c6c-5950-88f9-6382cfeafd12/refund \
  -H "Authorization: Bearer <bob_token>" \
  -H "Content-Type: application/json" \
  -d '{
    "amount": "250.00",
    "reason": "Customer billing dispute",
    "idempotency_key": "refund-req-20261202-001",
    "approval_token": "1733142000.aaaaaaa1-1111-1111-1111-111111111111.<hmac_hex>"
  }'
```
**HTTP Status: `200 OK`**
```json
{
  "invoice_id": "769a2504-7c6c-5950-88f9-6382cfeafd12",
  "amount": "250.00",
  "status": "refunded",
  "refunded_amount": "250.00",
  "remaining_balance": "0.00",
  "idempotency_key": "refund-req-20261202-001",
  "audit_log_id": "uuid",
  "message": "Refund executed successfully"
}
```
*Token replay protection*: Approval token signatures are checked against `audit_logs` on execution; replaying or tampering returns `403 FORBIDDEN`. Repeating the same `idempotency_key` returns the cached `200 OK` result without double-refunding.

---

### Tool 3: `create_ticket`
* **Route**: `POST /api/v1/tickets`
* **Rules**: Customer callers automatically bind their own `customer_id`; staff callers (`ticket.write:org`) must provide `customer_id` in the same org (`404` if cross-tenant).
```bash
curl -X POST http://localhost:8000/api/v1/tickets \
  -H "Authorization: Bearer <charlie_token>" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "System login latency",
    "description": "API responses are taking > 3 seconds during peak hours.",
    "category": "Technical",
    "priority": "high",
    "channel": "web",
    "product_name": "Enterprise Cloud Suite"
  }'
```

---

### Tool 4: `get_ticket_details` & `search_tickets`
* **Detail Route**: `GET /api/v1/tickets/{ticket_id}` (and `GET /api/v1/tickets/{ticket_id}/messages` for dialogue history)
* **Search Route**: `GET /api/v1/tickets?query=&status=&priority=&category=&limit=10&offset=0`
```bash
curl -X GET "http://localhost:8000/api/v1/tickets?query=latency&category=Technical&limit=10" \
  -H "Authorization: Bearer <bob_token>"
```

---

### Tool 5: `add_internal_note` (Staff Internal Only)
* **Route**: `POST /api/v1/tickets/{ticket_id}/notes`
* **RBAC Rule**: Requires `ticket.note:write`. Customers attempting this endpoint receive `403 FORBIDDEN`.
```bash
curl -X POST http://localhost:8000/api/v1/tickets/c1111111-1111-1111-1111-111111111111/notes \
  -H "Authorization: Bearer <bob_token>" \
  -H "Content-Type: application/json" \
  -d '{"note": "Escalated to engineering L2. Verified customer tier is Gold."}'
```

---

### Tool 6: `update_ticket_status`
* **Route**: `PATCH /api/v1/tickets/{ticket_id}/status`
* **Valid Status Values**: `open`, `in_progress`, `resolved`, `closed`
* **RBAC Rule**: Customers can only close their own resolved tickets (`resolved` -> `closed`). Agents/Admins (`ticket.status:update`) transition per the state machine (`409 CONFLICT` on invalid transitions).
```bash
curl -X PATCH http://localhost:8000/api/v1/tickets/c1111111-1111-1111-1111-111111111111/status \
  -H "Authorization: Bearer <bob_token>" \
  -H "Content-Type: application/json" \
  -d '{"status": "in_progress"}'
```

---

## 4. Akshit Chandel — RAG / Knowledge Base Integration Runbook (REST-Only Delegation)

### Architecture & Vector Specification
* **Transport**: REST API ONLY (`http://localhost:8000/api/v1/kb` and `/api/v1/kb/search`) with `Authorization: Bearer <token>`. Do **not** connect directly to PostgreSQL `knowledge_base_articles` as `postgres:postgres`.
* **Model**: `sentence-transformers/all-MiniLM-L6-v2` (**384-dim**, unit-normalized vectors, exact cosine `<=>` distance).
* **Reranking**: Any optional cross-encoder reranking runs in-process inside `cp-rag_service` (feature-toggled) on the candidates returned by `POST /api/v1/kb/search`.

### Ingestion (`POST /api/v1/kb` & `POST /api/v1/kb/batch`)
Requires admin token (`role.manage` or `*`). Use `/api/v1/kb/batch` to atomically ingest up to 100 chunks for a document in a single call:
```bash
curl -X POST http://localhost:8000/api/v1/kb/batch \
  -H "Authorization: Bearer <alice_token>" \
  -H "Content-Type: application/json" \
  -d '{
    "document_id": "11111111-2222-3333-4444-555555555555",
    "chunks": [
      {
        "chunk_index": 0,
        "title": "Refund Policy SOP",
        "content": "Refunds above $100 require supervisor approval...",
        "access_level": "internal_staff",
        "embedding": [0.012, -0.044]
      }
    ]
  }'
```
Single-chunk ingestion remains available at `POST /api/v1/kb`.

### Semantic Retrieval (`POST /api/v1/kb/search`)
Embed the user query string into a 384-dim unit vector and delegate retrieval to the backend (PostgreSQL RLS + `authorized_kb_tiers` are enforced automatically):
```bash
curl -X POST http://localhost:8000/api/v1/kb/search \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "query_embedding": [0.012, -0.044],
    "limit": 5,
    "min_similarity": null,
    "sibling_window": 0
  }'
```
* **Pure Vector Baseline**: Omit `query` (`null`) when sending `query_embedding` (passing `query` adds an `ILIKE` filter).
* **`min_similarity` (Optional, default `null`)**: Float in `[0.0, 1.0]`. Filters `(1 - cosine_distance) >= min_similarity` before `limit`.
* **`sibling_window` (Optional, default `0`, max `3`)**: Expands each primary hit with `[chunk_index - w, chunk_index + w]` in ascending chunk order (`is_sibling: true` on expanded neighbors), strictly enforcing `org_id` and `authorized_kb_tiers`.

---

## 5. Shashank — LangGraph Orchestrator Integration Runbook

### Dedicated Database, Schema & User
* **Database**: `orchestrator_db` (provisioned in `docker/init-db.sh`)
* **User**: `orchestrator_user`
* **Password**: `orchestrator_pass`
* **Dedicated Schema**: `orchestrator` (`AUTHORIZATION orchestrator_user`)
* **Permissions**: Full ownership of `orchestrator` schema inside `orchestrator_db`; access to `support_ai_db` `public` business tables is revoked to prevent unlogged state mutations.

### State Graph Checkpoint Persistence
Point LangGraph checkpointers (e.g. `PostgresSaver`) to:
```text
postgresql+asyncpg://orchestrator_user:orchestrator_pass@localhost:5432/orchestrator_db
```
Configure your checkpointer table within the `orchestrator` schema:
```python
# Example checkpointer setup
checkpointer = PostgresSaver.from_conn_string(
    "postgresql://orchestrator_user:orchestrator_pass@localhost:5432/orchestrator_db",
    schema="orchestrator"
)
```

### LangGraph HITL State Machine Flow
```mermaid
stateDiagram-v2
    [*] --> AgentTriage: User asks question / refund
    AgentTriage --> ExecuteDirect: Refund <= $100
    ExecuteDirect --> [*]: Refund Success

    AgentTriage --> InterruptNode: Refund > $100 (400 REQUIRES_APPROVAL)
    InterruptNode --> WaitSupervisor: Pause Graph & request Admin approval
    WaitSupervisor --> SupervisorApproved: Admin calls /approve-refund & resume /refund
    WaitSupervisor --> SupervisorRejected: Supervisor declines
    SupervisorApproved --> [*]: Graph Resumes & Emits Success
    SupervisorRejected --> [*]: Graph Resumes & Emits Rejection
```

---

## 6. Standardized Error Response Model (CONTRACTS.md §3)

All endpoints strictly adhere to this JSON format on failures:
```json
{
  "error": {
    "code": "ERROR_CODE_STRING",
    "message": "Human-readable explanation of error.",
    "details": null
  }
}
```

### Canonical Error Codes
| HTTP Status | Error Code | Description |
|---|---|---|
| `400 Bad Request` | `BAD_REQUEST` | Business-rule failure (e.g., refund exceeds remaining balance) |
| `400 Bad Request` | `REQUIRES_APPROVAL` | Refund exceeds threshold ($100) and requires `approval_token` |
| `401 Unauthorized` | `UNAUTHORIZED` | Invalid, missing, or expired JWT token / disabled account |
| `403 Forbidden` | `FORBIDDEN` | Missing RBAC permission or invalid/expired/replayed `approval_token` |
| `404 Not Found` | `NOT_FOUND` | Resource does not exist or belongs to another tenant |
| `409 Conflict` | `CONFLICT` | Illegal ticket status transition or duplicate resource |
| `422 Unprocessable` | `VALIDATION_ERROR` | Request schema validation failed |
| `500 Server Error` | `INTERNAL_ERROR` | Unhandled backend exception |
| `503 Unavailable` | `SERVICE_UNAVAILABLE` | Database or Redis readiness probe failed |

---

## 7. Admin User Management & Audit Log Inspection (`role.manage`)

* **List Users**: `GET /api/v1/users?query=&is_active=&role_id=&limit=20&offset=0`
* **Create User**: `POST /api/v1/users` (`email`, `full_name`, `password`, `role_id`, optional `customer_id`, `is_active`)
* **Get / Update User**: `GET /api/v1/users/{user_id}` and `PATCH /api/v1/users/{user_id}` (`full_name`, `role_id`, `is_active` — immediately invalidates `cache:user:{user_id}` in Redis and logs `user.update`)
* **Inspect Audit Logs**: `GET /api/v1/audit-logs?action=&resource_type=&resource_id=&actor_id=&limit=20&offset=0` and `GET /api/v1/audit-logs/{audit_id}` (covers `refund.*`, `user.*`, `role.*`, `kb.*` mutations)
