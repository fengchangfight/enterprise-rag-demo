# 17 — Tenant Model & Isolation

## Tenants

3 tenants. Boundaries align with legal/contractual separation, not org chart.

| Tenant | Users | Type | Isolation |
|--------|-------|------|-----------|
| **AcmeCorp** | 8,500 | Organization | Single company. All internal docs. ACL does all segmentation. |
| **AuditPartners** | 15 | External partner | Different legal entity. Cross-tenant read to AcmeCorp compliance docs only. |
| **Platform** | 200 | System operator | Runs the RAG platform. Super-admin across all tenants. |

## Why Not Per-Department Tenants

Department boundaries (Engineering, HR, Legal) are ACL groups, not tenants. Cross-department access is normal in a company: Legal reviews engineering postmortems, HR needs onboarding docs from every department, the CEO needs everything. Tenant boundaries would block legitimate access or require complex cross-tenant sharing.

## What Makes a Tenant Boundary

| Boundary | Mechanism | Example |
|----------|-----------|---------|
| Different company | **Tenant** | AcmeCorp ≠ AuditPartners LLC |
| Data residency (EU vs US) | **Tenant** | GDPR: EU data stays in EU |
| Different department | **ACL group** | Engineering, HR, Legal — all in AcmeCorp tenant |
| Different classification | **ACL attribute** | public / internal / confidential / restricted |
| Acquired subsidiary (post-integration) | **ACL group** | Merged into parent company |
| External auditor | **Tenant** + cross-tenant grant | Limited contractual access |

## Per-Tenant Isolation

Each tenant has independent:
- Qdrant collection (`rag_{tenant_id}`)
- PostgreSQL rows filtered by `tenant_id` column
- Keycloak groups and role assignments
- OpenFGA authorization model instance
- Pipeline, prompt, and model registrations
- Rate limit and quota configuration

Cross-tenant access is explicitly granted, not implicit. AuditPartners can read AcmeCorp compliance docs because AcmeCorp admin granted it, not because the system allows it by default.

## Tenant Configuration

```json
{
  "id": "00000000-0000-0000-0000-000000000001",
  "name": "acmecorp",
  "display_name": "AcmeCorp",
  "type": "organization",
  "settings": {
    "max_users": 10000,
    "doc_max_versions": 5,
    "default_classification": "internal",
    "data_residency": "us-east"
  }
}
```

## ACL Within a Tenant

All internal segmentation is ACL-driven via OpenFGA:

```
AcmeCorp tenant (8,500 users)
├── Org Group: Engineering (2,100)
│   ├── Team: Platform Engineering (350)
│   ├── Team: Product Engineering (800)
│   ├── Team: AI-ML (300)
│   └── Team: Architecture (150)
├── Org Group: HR (180)
│   ├── Team: Talent Acquisition (60)
│   ├── Team: Compensation & Benefits (30)
│   └── Team: People Operations (50)
├── Org Group: Legal (280)
│   ├── Team: Corporate Legal (60)
│   └── Team: Compliance (25)
└── ... (Finance, Sales, Operations, Support, Executive)
```

Each document has:
- `owner_group` — which team owns it
- `classification` — public / internal / confidential / restricted
- `viewer_groups` — additional teams with read access
- `viewer_users` — explicit user allowlist (for restricted docs)

ACL check per query: `user → group membership → document.access → allowed/denied`.
