# Multi-Tenant B2B Customer Support AI — Relational Database Schema (Normalized Dynamic RBAC)

This document contains the official Entity-Relationship (ER) specification for the Multi-Tenant B2B Customer Support AI backend. The schema implements Third Normal Form (3NF) relational architecture, including strict tenant boundaries anchored by `organizations`, and a fully normalized dynamic Role-Based Access Control (RBAC) model using a `permissions` catalog and `role_permissions` junction table.

---

## 1. Interactive Mermaid Entity-Relationship Diagram

```mermaid
erDiagram
    ORGANIZATIONS ||--o{ ROLES : "defines roles"
    ORGANIZATIONS ||--o{ USERS : "has staff"
    ORGANIZATIONS ||--o{ CUSTOMERS : "has customers"
    ORGANIZATIONS ||--o{ TICKETS : "owns"
    ORGANIZATIONS ||--o{ TICKET_MESSAGES : "scopes"
    ORGANIZATIONS ||--o{ TICKET_NOTES : "scopes"
    ORGANIZATIONS ||--o{ INVOICES : "issues"
    ORGANIZATIONS ||--o{ AUDIT_LOGS : "records"
    ORGANIZATIONS ||--o{ KNOWLEDGE_BASE_ARTICLES : "owns KB"

    ROLES ||--o{ ROLE_PERMISSIONS : "assigned"
    PERMISSIONS ||--o{ ROLE_PERMISSIONS : "mapped to"

    ROLES ||--o{ USERS : "assigned to"

    CUSTOMERS ||--o{ TICKETS : "submits"
    CUSTOMERS ||--o{ INVOICES : "billed to"

    USERS ||--o{ TICKETS : "assigned to"
    USERS ||--o{ TICKET_NOTES : "authors"
    USERS ||--o{ AUDIT_LOGS : "performs"

    TICKETS ||--o{ TICKET_MESSAGES : "contains conversation"
    TICKETS ||--o{ TICKET_NOTES : "contains private staff notes"
    TICKETS ||--o{ INVOICES : "associated refund or bill"

    ORGANIZATIONS {
        uuid id PK
        string name "Company Name"
        string slug UK "tenant-slug"
        timestamptz created_at
    }

    ROLES {
        uuid id PK
        uuid org_id FK "organizations.id"
        string name "super-admin, Org_Admin, Support_Agent..."
        text description
        boolean is_system "protected default role"
        timestamptz created_at
        timestamptz updated_at
    }

    PERMISSIONS {
        uuid id PK
        string slug UK "ticket.read:org, refund.issue, role.manage"
        string name "Human-readable action name"
        string category "tickets | billing | roles | admin"
        text description "Operational permission scope"
        timestamptz created_at
    }

    ROLE_PERMISSIONS {
        uuid role_id PK, FK "roles.id (ON DELETE CASCADE)"
        uuid permission_id PK, FK "permissions.id (ON DELETE CASCADE)"
        timestamptz created_at
    }

    USERS {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid role_id FK "roles.id (dynamic role)"
        string email UK
        string hashed_password
        string full_name
        timestamptz created_at
        timestamptz updated_at
    }

    CUSTOMERS {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid user_id FK "users.id (nullable)"
        string full_name
        string email
        string phone
        int age "nullable (Kaggle)"
        string gender "nullable (Kaggle)"
        jsonb metadata "extensible attributes"
        timestamptz created_at
    }

    TICKETS {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid customer_id FK "customers.id"
        uuid assigned_agent_id FK "users.id (nullable)"
        string title "Ticket Subject"
        text description
        string status "open | in_progress | resolved | closed"
        string priority "low | medium | high | urgent"
        string category "billing | technical | general"
        string channel "chat | email | web | phone"
        string product_name "product context"
        text resolution "solution summary"
        int csat_rating "1-5 satisfaction rating"
        timestamptz first_response_at "live SLA metric"
        timestamptz resolved_at "live SLA metric"
        timestamptz created_at
        timestamptz updated_at
    }

    TICKET_MESSAGES {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid ticket_id FK "tickets.id"
        string sender_type "customer | support_agent | ai_agent | system"
        uuid sender_id FK "nullable for AI"
        text body "visible dialogue turn"
        timestamptz created_at
    }

    TICKET_NOTES {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid ticket_id FK "tickets.id"
        uuid author_id FK "users.id (staff)"
        text note "staff-only private whisper"
        timestamptz created_at
    }

    INVOICES {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid customer_id FK "customers.id"
        uuid ticket_id FK "tickets.id (nullable)"
        string product_name "Product Purchased"
        decimal amount "financial balance"
        string currency "USD"
        string status "paid | pending | refunded"
        decimal refunded_amount "default 0.00"
        timestamptz created_at "Date of Purchase"
        timestamptz updated_at
    }

    AUDIT_LOGS {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid actor_id FK "users.id"
        string action "ticket.create | role.create | role.edit"
        string resource_type "tickets | roles | invoices"
        uuid resource_id
        jsonb details "payload / changes"
        timestamptz created_at
    }

    KNOWLEDGE_BASE_ARTICLES {
        uuid id PK
        uuid org_id FK "organizations.id"
        uuid document_id "source document group"
        int chunk_index "0, 1, 2..."
        string title
        text content
        string access_level "public | internal_staff | admin_only"
        vector embedding "384-dim dense vector (all-MiniLM-L6-v2)"
        timestamptz created_at
    }
```

---

## 2. Table Cardinality & Relationship Matrix

| Primary Entity | Foreign Key Target | Relationship | Cardinality | Constraint Rules | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ORGANIZATIONS` | `ROLES` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Organizations own role definitions. |
| `ORGANIZATIONS` | `USERS` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Staff users belong to a tenant organization. |
| `ROLES` | `USERS` | 1-to-Many | `1 : N` | `ON DELETE RESTRICT` | Each user is assigned exactly one dynamic role. Roles with assigned users cannot be dropped without reassignment. |
| **`ROLES`** | **`ROLE_PERMISSIONS`** | **1-to-Many** | **`1 : N`** | **`ON DELETE CASCADE`** | A role maps to multiple permission junction records. Deleting a role purges its mappings. |
| **`PERMISSIONS`**| **`ROLE_PERMISSIONS`** | **1-to-Many** | **`1 : N`** | **`ON DELETE CASCADE`** | A canonical permission maps to multiple roles. Deleting a permission purges all its assignments. |
| **`ROLES`** | **`PERMISSIONS`** | **Many-to-Many** | **`M : N`** | **Bridged via `ROLE_PERMISSIONS`** | Roles can have many permissions; permissions can belong to many roles. |
| `ORGANIZATIONS` | `CUSTOMERS` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Customer profiles are strictly scoped to the tenant organization. |
| `CUSTOMERS` | `TICKETS` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Customer submits support tickets. |
| `USERS` | `TICKETS` | 1-to-Many | `1 : N` | `ON DELETE SET NULL` | Assigned support agent. Set to `NULL` if agent account is removed. |
| `TICKETS` | `TICKET_MESSAGES`| 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Chronological multi-turn dialogue of the ticket. |
| `TICKETS` | `TICKET_NOTES` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Internal staff whispers visible only to support agents. |
| `CUSTOMERS` | `INVOICES` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Invoices and billing transactions billed to customers. |
| `TICKETS` | `INVOICES` | 1-to-Many | `1 : N` | `ON DELETE SET NULL` | Specific ticket associated with a disputed charge or refund. |
| `ORGANIZATIONS` | `AUDIT_LOGS` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Immutable security audit trail. |
| `ORGANIZATIONS` | `KNOWLEDGE_BASE_ARTICLES` | 1-to-Many | `1 : N` | `ON DELETE CASCADE` | Tenant-specific vector knowledge base. |

---

## 3. Normalized RBAC Schema vs. JSONB Array

### Architecture Comparison

```
LEGACY JSONB PATTERN:
  +-----------------------------------------------------+
  | roles                                               |
  | - id: UUID                                          |
  | - name: "Support_Agent"                             |
  | - permissions: ["ticket.read:org", "refund.issue"]  | <-- Unvalidated text strings
  +-----------------------------------------------------+

NORMALIZED RELATIONAL PATTERN (3NF):
  +--------------------+        +---------------------+        +--------------------+
  | roles              |        | role_permissions    |        | permissions        |
  | - id: UUID (PK)    | 1    N | - role_id (PK, FK)  | N    1 | - id: UUID (PK)    |
  | - name: VARCHAR    |<-------|- permission_id (FK)-|------->|- slug: VARCHAR(UK) |
  | - is_system: BOOL  |        | - created_at        |        | - name: VARCHAR    |
  +--------------------+        +---------------------+        | - category: VARCHAR|
                                                               +--------------------+
```

### Technical Rationale for Normalization

1. **Foreign Key Enforcement**: In the JSONB design, a typo such as `"tiket.read:org"` passes silently into the database. In the relational design, inserting an invalid `permission_id` raises a PostgreSQL foreign key violation (`23503: foreign_key_violation`).
2. **Elimination of Data Duplication**: The junction table uses compact 16-byte UUID binary pointers (`role_id`, `permission_id`). Modifying a permission description or category requires 1 update in the `permissions` table, with zero touch to roles or user tables.
3. **High-Performance Querying via B-Tree Indexes**: Checking if a role has a permission is a primary key lookup on the composite index `(role_id, permission_id)` (`O(log N)`), outperforming full JSONB string array scans (`@> '["ticket.read:org"]'`).
4. **Dynamic Permission API Support**: Enables dedicated REST endpoints:
   - `GET /api/v1/permissions`: Returns all assignable system permissions grouped by category for frontend UI permission pickers.
   - `POST /api/v1/roles/{role_id}/permissions`: Atomically assigns or revokes permissions without race conditions on JSON document writes.
5. **Bidirectional Auditability**: Instantly answers queries such as *"Which roles grant `refund.issue`?"* via `SELECT role_id FROM role_permissions WHERE permission_id = :id;` using index scans rather than sequential JSONB containment queries.
