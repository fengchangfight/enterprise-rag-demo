-- ============================================================
-- Enterprise Directory: Departments, Groups, Users
-- ============================================================

-- Organization groups (departments within a tenant)
CREATE TABLE IF NOT EXISTS org_groups (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    name            VARCHAR(128) NOT NULL,
    parent_id       UUID REFERENCES org_groups(id),   -- self-referencing hierarchy
    group_type      VARCHAR(32) NOT NULL DEFAULT 'department',  -- 'division','department','team'
    description     TEXT,
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, name)
);

CREATE INDEX IF NOT EXISTS idx_groups_tenant ON org_groups(tenant_id);
CREATE INDEX IF NOT EXISTS idx_groups_parent ON org_groups(parent_id);

-- Users directory (full 10,000-person org)
CREATE TABLE IF NOT EXISTS users (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID REFERENCES tenants(id),
    email           VARCHAR(256) NOT NULL,
    username        VARCHAR(128) NOT NULL,
    first_name      VARCHAR(128),
    last_name       VARCHAR(128),
    display_name    VARCHAR(256),
    employee_id     VARCHAR(16),
    department      VARCHAR(128),         -- primary department name
    title           VARCHAR(256),
    manager_id      UUID REFERENCES users(id),
    role            VARCHAR(32) DEFAULT 'viewer',  -- 'admin','editor','viewer'
    is_active       BOOLEAN DEFAULT true,
    keycloak_id     VARCHAR(64),           -- Keycloak user UUID (NULL = not in Keycloak, POC only)
    hire_date       DATE,
    metadata        JSONB DEFAULT '{}',
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(email),
    UNIQUE(username)
);

CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id);
CREATE INDEX IF NOT EXISTS idx_users_dept ON users(department);
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
CREATE INDEX IF NOT EXISTS idx_users_manager ON users(manager_id);

-- User-to-group membership (many-to-many)
CREATE TABLE IF NOT EXISTS user_groups (
    user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_id        UUID NOT NULL REFERENCES org_groups(id) ON DELETE CASCADE,
    membership_type VARCHAR(32) DEFAULT 'member',  -- 'member','manager','lead'
    joined_at       TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY(user_id, group_id)
);

CREATE INDEX IF NOT EXISTS idx_ug_user ON user_groups(user_id);
CREATE INDEX IF NOT EXISTS idx_ug_group ON user_groups(group_id);

-- ============================================================
-- Seed: Org Structure (AcmeCorp — 3 tenants, 8 divisions, 40+ teams)
-- ============================================================

-- AcmeCorp divisions (top-level groups)
INSERT INTO org_groups (id, tenant_id, name, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000001', '00000000-0000-0000-0000-000000000001', 'Engineering', 'division', 'Engineering Division — 2,100 employees'),
    ('00000000-1000-4000-8000-000000000002', '00000000-0000-0000-0000-000000000001', 'HR', 'division', 'Human Resources — 180 employees'),
    ('00000000-1000-4000-8000-000000000003', '00000000-0000-0000-0000-000000000001', 'Legal', 'division', 'Legal & Compliance — 280 employees'),
    ('00000000-1000-4000-8000-000000000004', '00000000-0000-0000-0000-000000000001', 'Finance', 'division', 'Finance — 200 employees'),
    ('00000000-1000-4000-8000-000000000005', '00000000-0000-0000-0000-000000000001', 'Sales', 'division', 'Sales & Marketing — 1,450 employees'),
    ('00000000-1000-4000-8000-000000000006', '00000000-0000-0000-0000-000000000001', 'Operations', 'division', 'Operations — 950 employees'),
    ('00000000-1000-4000-8000-000000000007', '00000000-0000-0000-0000-000000000001', 'Support', 'division', 'Customer Support — 750 employees'),
    ('00000000-1000-4000-8000-000000000008', '00000000-0000-0000-0000-000000000001', 'Executive', 'division', 'Executive Leadership — 40 employees'),
    ('00000000-1000-4000-8000-000000000009', '00000000-0000-0000-0000-000000000001', 'Product', 'division', 'Product Management & Design — 450 employees')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Engineering teams
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000101', '00000000-0000-0000-0000-000000000001', 'Platform Engineering', '00000000-1000-4000-8000-000000000001', 'department', 'Infrastructure, SRE, DB, Security'),
    ('00000000-1000-4000-8000-000000000102', '00000000-0000-0000-0000-000000000001', 'Product Engineering', '00000000-1000-4000-8000-000000000001', 'department', 'Frontend, Backend, Mobile, QA'),
    ('00000000-1000-4000-8000-000000000103', '00000000-0000-0000-0000-000000000001', 'AI/ML', '00000000-1000-4000-8000-000000000001', 'department', 'ML Platform, NLP, Computer Vision'),
    ('00000000-1000-4000-8000-000000000104', '00000000-0000-0000-0000-000000000001', 'Architecture', '00000000-1000-4000-8000-000000000001', 'department', 'System Architecture & Design Review'),
    ('00000000-1000-4000-8000-000000000105', '00000000-0000-0000-0000-000000000001', 'Data Engineering', '00000000-1000-4000-8000-000000000001', 'department', 'Data Pipelines & Analytics Infrastructure')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Sub-teams within Platform Engineering
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000201', '00000000-0000-0000-0000-000000000001', 'Infrastructure', '00000000-1000-4000-8000-000000000101', 'team', 'Cloud infrastructure, K8s, networking'),
    ('00000000-1000-4000-8000-000000000202', '00000000-0000-0000-0000-000000000001', 'SRE', '00000000-1000-4000-8000-000000000101', 'team', 'Site Reliability Engineering'),
    ('00000000-1000-4000-8000-000000000203', '00000000-0000-0000-0000-000000000001', 'Database Engineering', '00000000-1000-4000-8000-000000000101', 'team', 'Database administration & optimization'),
    ('00000000-1000-4000-8000-000000000204', '00000000-0000-0000-0000-000000000001', 'Security Engineering', '00000000-1000-4000-8000-000000000101', 'team', 'Security tooling & incident response'),
    ('00000000-1000-4000-8000-000000000205', '00000000-0000-0000-0000-000000000001', 'Developer Experience', '00000000-1000-4000-8000-000000000101', 'team', 'CI/CD, tooling, developer productivity')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Sub-teams within Product Engineering
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000301', '00000000-0000-0000-0000-000000000001', 'Frontend', '00000000-1000-4000-8000-000000000102', 'team', 'Web & mobile frontend'),
    ('00000000-1000-4000-8000-000000000302', '00000000-0000-0000-0000-000000000001', 'Backend', '00000000-1000-4000-8000-000000000102', 'team', 'API & service development'),
    ('00000000-1000-4000-8000-000000000303', '00000000-0000-0000-0000-000000000001', 'Mobile', '00000000-1000-4000-8000-000000000102', 'team', 'iOS & Android apps'),
    ('00000000-1000-4000-8000-000000000304', '00000000-0000-0000-0000-000000000001', 'QA', '00000000-1000-4000-8000-000000000102', 'team', 'Quality assurance & testing')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Sub-teams within AI/ML
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000401', '00000000-0000-0000-0000-000000000001', 'ML Platform', '00000000-1000-4000-8000-000000000103', 'team', 'ML infrastructure & serving'),
    ('00000000-1000-4000-8000-000000000402', '00000000-0000-0000-0000-000000000001', 'NLP', '00000000-1000-4000-8000-000000000103', 'team', 'Natural Language Processing'),
    ('00000000-1000-4000-8000-000000000403', '00000000-0000-0000-0000-000000000001', 'Computer Vision', '00000000-1000-4000-8000-000000000103', 'team', 'Image & video ML')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- HR departments
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000501', '00000000-0000-0000-0000-000000000001', 'Talent Acquisition', '00000000-1000-4000-8000-000000000002', 'department', 'Recruiting & hiring'),
    ('00000000-1000-4000-8000-000000000502', '00000000-0000-0000-0000-000000000001', 'People Operations', '00000000-1000-4000-8000-000000000002', 'department', 'Employee relations & operations'),
    ('00000000-1000-4000-8000-000000000503', '00000000-0000-0000-0000-000000000001', 'Compensation & Benefits', '00000000-1000-4000-8000-000000000002', 'department', 'Comp, benefits & equity'),
    ('00000000-1000-4000-8000-000000000504', '00000000-0000-0000-0000-000000000001', 'Learning & Development', '00000000-1000-4000-8000-000000000002', 'department', 'Training & career development')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Legal departments
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000601', '00000000-0000-0000-0000-000000000001', 'Corporate Legal', '00000000-1000-4000-8000-000000000003', 'department', 'Contracts, IP, corporate governance'),
    ('00000000-1000-4000-8000-000000000602', '00000000-0000-0000-0000-000000000001', 'Compliance', '00000000-1000-4000-8000-000000000003', 'department', 'Regulatory compliance & audit'),
    ('00000000-1000-4000-8000-000000000603', '00000000-0000-0000-0000-000000000001', 'Internal Audit', '00000000-1000-4000-8000-000000000003', 'department', 'Internal controls & SOX')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Sales departments
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000701', '00000000-0000-0000-0000-000000000001', 'Enterprise Sales', '00000000-1000-4000-8000-000000000005', 'department', 'Large enterprise accounts'),
    ('00000000-1000-4000-8000-000000000702', '00000000-0000-0000-0000-000000000001', 'Sales Engineering', '00000000-1000-4000-8000-000000000005', 'department', 'Technical pre-sales'),
    ('00000000-1000-4000-8000-000000000703', '00000000-0000-0000-0000-000000000001', 'Marketing', '00000000-1000-4000-8000-000000000005', 'department', 'Brand, content, demand gen'),
    ('00000000-1000-4000-8000-000000000704', '00000000-0000-0000-0000-000000000001', 'Customer Success', '00000000-1000-4000-8000-000000000005', 'department', 'Post-sales & renewals')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Operations departments
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000801', '00000000-0000-0000-0000-000000000001', 'IT Operations', '00000000-1000-4000-8000-000000000006', 'department', 'Corporate IT & helpdesk'),
    ('00000000-1000-4000-8000-000000000802', '00000000-0000-0000-0000-000000000001', 'Network Operations', '00000000-1000-4000-8000-000000000006', 'department', 'Network infrastructure & monitoring'),
    ('00000000-1000-4000-8000-000000000803', '00000000-0000-0000-0000-000000000001', 'Vendor Management', '00000000-1000-4000-8000-000000000006', 'department', 'Third-party vendor relationships')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Support departments
INSERT INTO org_groups (id, tenant_id, name, parent_id, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000000901', '00000000-0000-0000-0000-000000000001', 'Tier 1 Support', '00000000-1000-4000-8000-000000000007', 'department', 'First-line customer support'),
    ('00000000-1000-4000-8000-000000000902', '00000000-0000-0000-0000-000000000001', 'Tier 2 Support', '00000000-1000-4000-8000-000000000007', 'department', 'Technical escalations'),
    ('00000000-1000-4000-8000-000000000903', '00000000-0000-0000-0000-000000000001', 'Tier 3 / Escalations', '00000000-1000-4000-8000-000000000007', 'department', 'Engineering escalations')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Platform tenant groups
INSERT INTO org_groups (id, tenant_id, name, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000001001', '00000000-0000-0000-0000-000000000003', 'Platform Engineering', 'division', 'Platform operations team'),
    ('00000000-1000-4000-8000-000000001002', '00000000-0000-0000-0000-000000000003', 'Security Operations', 'division', 'Platform security team')
ON CONFLICT (tenant_id, name) DO NOTHING;

-- Audit tenant groups
INSERT INTO org_groups (id, tenant_id, name, group_type, description) VALUES
    ('00000000-1000-4000-8000-000000001101', '00000000-0000-0000-0000-000000000002', 'External Audit', 'division', 'External audit firm personnel')
ON CONFLICT (tenant_id, name) DO NOTHING;
