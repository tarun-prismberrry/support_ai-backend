## Summary
<!-- Concise description of the change and why it is needed. -->

## Related Docs / Contract
- Updates `docs/CONTRACTS.md` or `docs/HANDOFF.md`? (Yes / No)
- Linked issue / milestone:

## Scope of Changes
- [ ] API Router / Schema (`app/api/`, `app/schemas/`)
- [ ] Database Model / Alembic Migration (`app/models/`, `migrations/`)
- [ ] Auth / RBAC / PostgreSQL RLS (`app/core/`)
- [ ] CI / Tooling / Docker (`.github/`, `Dockerfile`, `docker-compose.yml`)
- [ ] Documentation (`docs/`)

## Multi-Tenancy & Security Checklist
- [ ] All queries filter by `org_id` and rely on `get_current_user` / `set_db_tenant_context` (tested under non-superuser `app_user`).
- [ ] Authorization checks permissions (`require_permission` / `has_permission`), never hardcoded role names.
- [ ] New endpoints return the canonical error envelope and preserve `404 NOT_FOUND` across tenant boundaries.
- [ ] If an Alembic migration was added, both `upgrade` and `downgrade` were verified.
- [ ] No direct SQL credentials (`postgres:postgres`) exposed to external services (`MCP` / `RAG`).

## Verification
```bash
uv run ruff check app tests
uv run pytest --cov=app tests/
```
- Ruff status:
- Pytest results & coverage:
