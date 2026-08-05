# 16 — Enterprise Directory, Users & ACL Design

> **Update (2026-08-05)**: OpenFGA has been removed from the implementation
> as overkill for the POC. ACL is now **tag-based**: each chunk carries
> `acl_tags`, and query-time enforcement is pushed down to Qdrant/PostgreSQL
> as a pre-filter. The OpenFGA DSL below documents the original design intent
> only.

Tenant model: 3 tenants (see `17-tenant-model.md`). Within AcmeCorp,
all segmentation is ACL-driven (8 org groups, 40+ teams).

## Scale Target

Mid-size enterprise: ~10,000 employees across 8 divisions, realistic hierarchy.

## Org Structure

### Company: AcmeCorp (8,500 employees)

```
ACME CORPORATION (acmecorp.com)
│
├── DIVISION: Engineering (2,100 people)
│   ├── DEPT: Platform Engineering (350)
│   │   ├── TEAM: Infrastructure (80)
│   │   │   ├── Alice Chen — Director, Platform Eng — ROLE: admin
│   │   │   ├── Bob Martinez — Sr Engineer — ROLE: editor
│   │   │   └── ... 78 engineers — ROLE: viewer
│   │   ├── TEAM: Developer Experience (90)
│   │   ├── TEAM: SRE (60)
│   │   ├── TEAM: Database Engineering (45)
│   │   └── TEAM: Security Engineering (75)
│   ├── DEPT: Product Engineering (800)
│   │   ├── TEAM: Frontend (200)
│   │   ├── TEAM: Backend (250)
│   │   ├── TEAM: Mobile (150)
│   │   ├── TEAM: Data Engineering (100)
│   │   └── TEAM: QA (100)
│   ├── DEPT: AI/ML (300)
│   │   ├── TEAM: ML Platform (120)
│   │   │   ├── Grace Liu — Sr ML Engineer — ROLE: admin
│   │   │   └── ...
│   │   ├── TEAM: NLP (100)
│   │   └── TEAM: Computer Vision (80)
│   ├── DEPT: Architecture (150)
│   └── DEPT: Engineering Management (500)
│
├── DIVISION: Product (450 people)
│   ├── DEPT: Product Management (150)
│   ├── DEPT: Design / UX (120)
│   ├── DEPT: Technical Writing (80)
│   │   ├── Carol Wang — Sr Tech Writer — ROLE: editor
│   │   └── ...
│   └── DEPT: Product Operations (100)
│
├── DIVISION: Sales & Marketing (1,450 people)
│   ├── DEPT: Enterprise Sales (400)
│   ├── DEPT: SMB Sales (300)
│   ├── DEPT: Sales Engineering (150)
│   ├── DEPT: Marketing (350)
│   └── DEPT: Customer Success (250)
│
├── DIVISION: Human Resources (180 people)
│   ├── DEPT: Talent Acquisition (60)
│   ├── DEPT: People Operations (50)
│   ├── DEPT: Compensation & Benefits (30)
│   │   ├── Dave Thompson — Compensation Manager — ROLE: admin
│   │   └── ...
│   ├── DEPT: Learning & Development (25)
│   └── DEPT: HR Business Partners (15)
│
├── DIVISION: Finance & Legal (280 people)
│   ├── DEPT: Corporate Finance (80)
│   ├── DEPT: Accounting (100)
│   ├── DEPT: Legal (60)
│   │   ├── Sarah Mitchell — General Counsel — ROLE: admin
│   │   └── ...
│   ├── DEPT: Compliance (25)
│   │   ├── Frank Okonkwo — Security Officer — ROLE: admin
│   │   └── ...
│   └── DEPT: Internal Audit (15)
│
├── DIVISION: Operations (950 people)
│   ├── DEPT: IT Operations (300)
│   ├── DEPT: Data Center Operations (200)
│   ├── DEPT: Network Operations (150)
│   ├── DEPT: Vendor Management (100)
│   └── DEPT: Facilities (200)
│
├── DIVISION: Customer Support (750 people)
│   ├── DEPT: Tier 1 Support (400)
│   ├── DEPT: Tier 2 Support (200)
│   ├── DEPT: Tier 3 / Escalations (100)
│   └── DEPT: Support Operations (50)
│
└── DIVISION: Executive (40 people)
    ├── CEO, CTO, CFO, CISO, CPO, CMO, CHRO, COO
    ├── VP × 12
    └── Executive Assistants × 20
```

### Tenants in the RAG System

Not every division needs a separate tenant. Tenants map to document ownership boundaries:

| Tenant ID | Name | Divisions | Users | Document types |
|-----------|------|-----------|-------|----------------|
| `tenant-eng` | Engineering | Engineering, Product, R&D | 2,550 | Runbooks, postmortems, design docs, architecture |
| `tenant-hr` | HR | HR, Executive | 220 | Policies, compensation, benefits, performance |
| `tenant-legal` | Legal & Compliance | Finance & Legal | 280 | Contracts, regulations, GDPR, audit reports |
| `tenant-sales` | Sales & Marketing | Sales, Marketing, Support | 2,200 | Sales playbooks, customer data, pitch decks |
| `tenant-ops` | Operations | Operations, IT | 950 | Runbooks, network diagrams, vendor contracts |
| `tenant-corp` | Corporate (cross-tenant) | ALL — company-wide docs | 8,500 | Company policies, employee handbook, SEC filings |

Total: 6 tenants, ~8,500 users mapped.

### Current ACL Model (Tag-Based)

Each chunk carries `acl_tags` (JSONB array). At crawl time, tags are derived
from the source container (e.g. Nextcloud group folder):

```json
{
  "acl_tags": ["engineering"]
}
```

Rules:
- Untagged chunks are visible to everyone.
- Tagged chunks are visible only when the user's groups intersect the chunk's tags.
- `classification` (public / internal / confidential / restricted) controls PII
  redaction at ingest and query, not the ACL allow/deny decision.

### Query-Time Enforcement

ACL is a **pre-filter** at the retrieval layer:

1. **Qdrant dense ANN** applies:
   ```json
   {
     "filter": {
       "must": [
         {
           "min_should": {
             "min_count": 1,
             "conditions": [
               { "is_empty": { "key": "acl_tags" } },
               { "key": "acl_tags", "match": { "any": ["engineering"] } }
             ]
           }
         }
       ]
     }
   }
   ```
2. **PostgreSQL BM25** applies:
   ```sql
   AND (c.acl_tags IS NULL
        OR c.acl_tags = '[]'::jsonb
        OR c.acl_tags ?| $user_groups)
   ```
3. **`query-api`** runs `ACLFilter.filter_chunks()` as a defensive secondary check.

### Example

```
Dave Thompson (groups=["hr"])
  queries: "What's the engineering promotion criteria?"

  1. ACL pre-filter limits retrieval to chunks tagged ["hr"] or untagged.
     → No engineering-tagged chunks are retrieved.
     → System returns normal RAG answer from public/untagged docs or
        "I cannot answer this question with confidence."

Dave Thompson (groups=["hr"])
  queries: "Show me the Q2 compensation review guidelines"

  1. Retrieval returns hr-tagged chunks, including:
     - "Compensation Review Guidelines" (acl_tags=["hr"])
     - "VP Compensation Plan" (acl_tags=["hr", "executive"])

  2. Dave is in "hr", so both intersect his groups → ALLOWED.

  3. Final: authorized chunks go to reranker and LLM.
```

### Original ACL Model (OpenFGA)

The following DSL documents the initial design intent. It is **not**
implemented in the current POC.

```dsl
model
  schema 1.1

type user

type division
  relations
    define member: [user]
    define admin: [user]
    define can_read: member

type department
  relations
    define parent_division: [division]
    define member: [user]
    define manager: [user]
    define can_read: member or manager or can_read from parent_division

type tenant
  relations
    define admin: [user]
    define editor: [user]
    define viewer: [user]
    define can_query: editor or viewer or admin
    define can_ingest: editor or admin
    define can_manage: admin

type document
  relations
    define owner_tenant: [tenant]
    define owner_dept: [department]
    define owner: [user]
    define classified_as: [classification]
    define can_read: owner or
                     (member from owner_dept and classified_as is not restricted) or
                     can_query from owner_tenant
    define can_edit: owner or can_manage from owner_tenant

type classification
  relations
    define public: [document]
    define internal: [document]
    define confidential: [department, document]
    define restricted: [user, document]
```

---

## User Generation

### Strategy

10,000 users is too many for Keycloak local demo (each has credentials, sessions,
caching overhead). Instead:

| Layer | Count | Where | Real or representative? |
|-------|-------|-------|------------------------|
| **Keycloak users** | 30 | Keycloak realm | Representative (1–2 per dept×role combo) |
| **ACL tags** | Derived from source folders | PostgreSQL + Qdrant payload | One set per chunk |
| **users table** | 10,000 | PostgreSQL | ALL users — full directory |
| **Login in demo** | 30 | Keycloak OIDC | Representative users can log in |

The system BEHAVES as if 10,000 users exist. ACLs are enforced for all 10,000.
Only the login experience is limited to 30 representative users (demo practicality).

### Representative Users (30 Keycloak accounts)

Selected to cover every tenant × role × department combination:

```
TENANT: Engineering (6 users)
├── alice.chen@acmecorp.com       Platform Eng / Director     / admin
├── bob.martinez@acmecorp.com     Platform Eng / Sr Engineer  / editor
├── carol.wang@acmecorp.com       Technical Writing / Writer  / editor
├── grace.liu@acmecorp.com        AI-ML / Sr ML Engineer      / admin
├── raj.patel@acmecorp.com        Product Eng / Engineer      / viewer
├── ming.zhao@acmecorp.com        SRE / On-Call Engineer      / viewer

TENANT: HR (4 users)
├── dave.thompson@acmecorp.com    Compensation / Manager      / admin
├── maria.garcia@acmecorp.com     People Ops / Specialist     / editor
├── james.wilson@acmecorp.com     Talent / Recruiter          / viewer
├── linda.kim@acmecorp.com        Benefits / Coordinator      / viewer

TENANT: Legal (4 users)
├── sarah.mitchell@acmecorp.com   Legal / General Counsel     / admin
├── frank.okonkwo@acmecorp.com    Compliance / Security Off.  / admin
├── diana.chen@acmecorp.com       Legal / Paralegal           / editor
├── tom.baker@acmecorp.com        Internal Audit / Auditor    / viewer

TENANT: Sales (4 users)
├── jennifer.nguyen@acmecorp.com  Enterprise Sales / VP      / admin
├── chris.odonnell@acmecorp.com   Sales Eng / Solutions Arch  / editor
├── amy.patel@acmecorp.com        Marketing / Content Mgr     / editor
├── kevin.lee@acmecorp.com        Customer Success / CSM     / viewer

TENANT: Operations (4 users)
├── eve.nakamura@acmecorp.com     IT Ops / SRE Lead          / admin
├── peter.zhang@acmecorp.com      Network Ops / Net Eng       / editor
├── olivia.brown@acmecorp.com     Data Center / Tech          / viewer
├── alex.turner@acmecorp.com      Facilities / Manager        / viewer

TENANT: Corporate (3 users — cross-tenant access)
├── janet.williams@acmecorp.com   Executive / CEO            / admin
├── mark.johnson@acmecorp.com     Executive / CTO            / admin
├── rachel.kim@acmecorp.com       Executive / CFO            / editor

PLATFORM ADMINS (5 users — system-wide access)
├── admin@acmecorp.com            Platform / System Admin    / super_admin
├── devops@acmecorp.com           Platform / DevOps          / admin
├── security@acmecorp.com         Platform / Security        / admin
├── auditor@acmecorp.com          Platform / Auditor         / viewer
└── oncall@acmecorp.com           Platform / On-Call         / admin
```

### User Generation Script

```sql
-- scripts/generate-users.sql
-- Generates 10,000 users across the org structure
-- Seed: 42 (reproducible)

-- Step 1: Create departments
INSERT INTO departments (id, name, tenant_id, parent_division)
VALUES
  ('dept-platform-eng', 'Platform Engineering', 'tenant-eng', 'Engineering'),
  ('dept-product-eng', 'Product Engineering', 'tenant-eng', 'Engineering'),
  ('dept-ai-ml', 'AI/ML', 'tenant-eng', 'Engineering'),
  -- ... 40+ departments across 6 tenants
;

-- Step 2: Generate users with realistic distribution
-- Python script: scripts/generate_users.py
--
-- Uses Faker library for realistic names, emails, job titles
-- Distribution:
--   Engineers: 2,100
--   Product: 450
--   Sales: 1,450
--   HR: 180
--   Finance/Legal: 280
--   Operations: 950
--   Support: 750
--   Executive: 40
--
-- Each user gets:
--   - Realistic name, email (first.last@acmecorp.com)
--   - Department assignment
--   - Role (admin: 5%, editor: 15%, viewer: 80%)
--   - Manager reference (reporting chain)
--   - Group memberships in Keycloak format
--   - ACL group tags derived from department
```

### Why Not 10,000 Keycloak Users

Keycloak with 10,000 users in Docker:
- Import time: ~10 minutes
- Memory: +500MB for user cache
- Each user has password credential → 10,000 bcrypt hashes
- Not useful for demo — nobody will log in as user #8,432

Instead: 30 Keycloak users for login + 10,000 PostgreSQL users for directory.
ACL enforcement is tag-based: a chunk's `acl_tags` are checked against the
user's groups at query time. The system IS a 10,000-person system for all
practical purposes except "can user #8,432 type their password."

---

## Document ACL Assignment

### Classification Rules (per division policy)

```
DIVISION        PUBLIC    INTERNAL    CONFIDENTIAL    RESTRICTED
──────────────────────────────────────────────────────────────
Engineering     5%        70%         20%              5%
HR              0%        40%         40%             20%
Legal           0%        10%         50%             40%
Sales           10%       60%         25%              5%
Operations      5%        65%         25%              5%
Corporate      20%        60%         15%              5%
```

### ACL Distribution on 500 Seed Documents

```
500 documents × realistic ACL assignment:

PUBLIC (40 docs):
  - Company handbook, holiday schedule, office map
  - All 10,000 users can read

INTERNAL (300 docs):
  - Runbooks, design docs, sales playbooks, support procedures
  - Visible to: document's owner tenant + department
  - ~2,000–5,000 users per doc

CONFIDENTIAL (120 docs):
  - Legal contracts, compensation data, security postmortems
  - Visible to: specific department only, or named users
  - ~50–500 users per doc

RESTRICTED (40 docs):
  - Executive compensation, M&A documents, board materials
  - Visible to: named individuals (5–20 people)
  - ~5–20 users per doc
```

### Example Document ACLs

```json
// Engineering runbook — internal
{
  "doc_id": "doc-runbook-redis",
  "title": "Redis Failover Procedure",
  "classification": "internal",
  "acl": {
    "owner_tenant": "tenant-eng",
    "owner_dept": "dept-platform-eng",
    "viewer_depts": ["dept-platform-eng", "dept-sre", "dept-db-eng"],
    "viewer_roles": ["admin", "editor", "viewer"],
    "public": false
  }
}

// Compensation review — confidential
{
  "doc_id": "doc-comp-review-q2",
  "title": "Q2 2026 Compensation Review",
  "classification": "confidential",
  "acl": {
    "owner_tenant": "tenant-hr",
    "owner_dept": "dept-compensation",
    "viewer_depts": ["dept-compensation", "dept-executive"],
    "viewer_roles": ["admin", "editor"],
    "viewer_users": ["dave.thompson", "janet.williams", "rachel.kim"],
    "public": false
  }
}

// Board meeting minutes — restricted
{
  "doc_id": "doc-board-july",
  "title": "Board Meeting Minutes — July 2026",
  "classification": "restricted",
  "acl": {
    "owner_tenant": "tenant-corp",
    "owner_dept": "dept-executive",
    "viewer_users": [
      "janet.williams", "mark.johnson", "rachel.kim",
      "sarah.mitchell", "frank.okonkwo"
    ],
    "viewer_roles": [],
    "viewer_depts": [],
    "public": false
  }
}
```

---

## SSO Login Flow (Keycloak)

### OIDC Flow

```
Browser (Chat UI)                    Keycloak                      RAG API
     │                                  │                             │
     │  1. Click "Login"                │                             │
     │ ─────────────────────────────►   │                             │
     │                                  │                             │
     │  2. Keycloak login page          │                             │
     │  (email + password)              │                             │
     │ ◄─────────────────────────────   │                             │
     │                                  │                             │
     │  3. Submit credentials           │                             │
     │ ─────────────────────────────►   │                             │
     │                                  │                             │
     │  4. Redirect with auth_code      │                             │
     │ ◄─────────────────────────────   │                             │
     │                                  │                             │
     │  5. Exchange code for tokens     │                             │
     │ ─────────────────────────────►   │                             │
     │                                  │                             │
     │  6. Access + Refresh + ID Token  │                             │
     │ ◄─────────────────────────────   │                             │
     │                                  │                             │
     │  7. API call with Bearer token   │                             │
     │ ───────────────────────────────────────────────────────────►  │
     │                                  │                             │
     │  8. Validate JWT (locally,       │                             │
     │     no Keycloak call needed)     │                             │
     │                                  │                             │
     │  9. Extract claims:              │                             │
     │     sub, email, groups, roles,   │                             │
     │     tenant_id, department        │                             │
     │                                  │                             │
     │  10. Apply tag-based ACL         │                             │
     │      pre-filter + local check    │                             │
     │                                  │                             │
     │  11. Execute query               │                             │
     │                                  │                             │
     │  12. Return response             │                             │
     │ ◄───────────────────────────────────────────────────────────  │
```

### JWT Claims (from Keycloak)

```json
{
  "sub": "d4e5f6a7-b8c9-4d0e-8f1a-2b3c4d5e6f7a",
  "email": "dave.thompson@acmecorp.com",
  "preferred_username": "dave.thompson",
  "given_name": "Dave",
  "family_name": "Thompson",
  "name": "Dave Thompson",
  "groups": [
    "/tenant-hr/editor",
    "/dept-compensation/manager"
  ],
  "realm_access": {
    "roles": ["rag-editor"]
  },
  "attributes": {
    "tenant_id": ["tenant-hr"],
    "department": ["dept-compensation"],
    "division": ["HR"],
    "employee_id": ["EMP-4521"],
    "manager_id": ["EMP-0001"],
    "title": ["Compensation Manager"]
  }
}
```

### Demo Login Experience

```
Chat UI → Click "Login" → Keycloak login page

┌──────────────────────────────────────────────┐
│           ACME CORP — RAG Platform           │
│                                              │
│   ┌──────────────────────────────────────┐   │
│   │ Email                                │   │
│   │ dave.thompson@acmecorp.com           │   │
│   └──────────────────────────────────────┘   │
│                                              │
│   ┌──────────────────────────────────────┐   │
│   │ Password                             │   │
│   │ ●●●●●●●●●●●●                         │   │
│   └──────────────────────────────────────┘   │
│                                              │
│   [ Sign In ]                                │
│                                              │
│   ──────── Demo Quick Switch ────────        │
│   [Alice Chen] [Bob Martinez] [Dave T.]      │
│   [Frank O.] [Grace Liu] [Eve N.] ...        │
│   (One-click login for demo purposes)        │
└──────────────────────────────────────────────┘
```

The "Demo Quick Switch" is a POC-only convenience: pre-filled credentials
for the 30 representative users. In production, this panel is removed and
users sign in with their real corporate credentials (Okta/Azure AD).

---

## ACL Testing Scenarios

### Scenario: Cross-Tenant Access Denied

```
User: bob.martinez@acmecorp.com (Engineering, editor)
Query: "Show me the Q2 compensation review"

→ Tenant check: bob can_query tenant-hr? → FALSE (bob is not in tenant-hr)
→ Response: "Access denied. You do not have access to HR documents."
→ Audit log: acl_denied, user=bob, tenant=hr, reason=cross_tenant
```

### Scenario: Same Tenant, Cross-Department Denied

```
User: raj.patel@acmecorp.com (Engineering, Product Eng, viewer)
Query: "Show me the security incident postmortem"

→ Tenant check: raj can_query tenant-eng? → TRUE
→ Retrieval finds: "Security Incident Postmortem" (dept=Security Eng, classification=confidential)
→ ACL filter: raj dept=Product Eng, doc dept=Security Eng → department mismatch
→ Chunk DENIED (raj is not in Security Engineering department)
→ Final: 19 of 20 chunks allowed, 1 denied
```

### Scenario: Restricted Document — Named Users Only

```
User: frank.okonkwo@acmecorp.com (Legal, Compliance, admin)
Query: "Board meeting minutes July 2026"

→ Tenant check: frank can_query tenant-corp? → TRUE
→ Retrieval finds: "Board Meeting Minutes July 2026" (restricted, viewer_users=[janet, mark, rachel, sarah, frank])
→ ACL filter: frank IS in viewer_users list → ALLOWED ✅

User: diana.chen@acmecorp.com (Legal, Paralegal, editor)
Same query → frank IS NOT in viewer_users → DENIED ❌
```

### Scenario: Public Document — Everyone

```
User: ANY user
Query: "Company holiday schedule"

→ Tenant check: user can_query tenant-corp? → TRUE (all users are in tenant-corp)
→ Retrieval finds: "Holiday Schedule 2026" (classification=public)
→ ACL filter: public → ALLOWED for all
```

---

## Discussion Questions

1. **10,000 real Keycloak users vs 30 representative + 10,000 in PG?** The latter is pragmatic for POC. ACL is tag-based on chunks, and the login experience is representative.

2. **Password policy**: For 30 Keycloak demo users, use simple passwords (changeme123). Production: enforce password policy + MFA. This is a Keycloak realm config change, not a code change.

3. **IdP Federation**: For the demo, Keycloak IS the IdP. For production, Keycloak becomes a broker → Okta/Azure AD. Configured via Keycloak Identity Provider settings. Zero code change — Traefik validates the same JWT format.

4. **Department hierarchy depth**: 4 levels (Division→Department→Team→User). Is that enough for realistic ACL scenarios, or do we need cross-functional groups (e.g. "All Directors across all divisions")? Tag-based ACL can represent cross-functional groups by adding multiple tags to a chunk.

5. **User offboarding simulation**: Should we include a demo scenario where an employee "leaves" and their access is revoked? Keycloak disable is sufficient; tag-based ACL has no per-user tuples to clean up.
