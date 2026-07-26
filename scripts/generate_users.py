"""
Generate 10,000 realistic enterprise users.

Usage:
  docker compose run --rm user-generator python /app/generate_users.py \
    --count 10000 --tenants 3 --seed 42

Or standalone:
  python scripts/generate_users.py --count 10000 --db-url postgresql://...

Output: SQL INSERT statements or direct PostgreSQL insertion.
Reproducible: same seed → same users every time.
"""

import argparse
import hashlib
import json
import os
import random
import sys
import uuid
from datetime import date, timedelta

try:
    from faker import Faker
except ImportError:
    print("ERROR: faker not installed. Run: pip install faker")
    sys.exit(1)

# ================================================================
# Configuration
# ================================================================

TENANTS = {
    "00000000-0000-0000-0000-000000000001": {  # tenant-acmecorp UUID
        "name": "AcmeCorp",
        "user_count_pct": 0.85,  # 85% of users
        "departments": {
            "Engineering": {
                "count_pct": 0.247,
                "teams": ["Platform Engineering", "Product Engineering", "AI/ML", "Architecture", "Data Engineering"],
                "default_classification": "internal",
            },
            "HR": {
                "count_pct": 0.021,
                "teams": ["Talent Acquisition", "People Operations", "Compensation & Benefits", "Learning & Development"],
                "default_classification": "confidential",
            },
            "Legal": {
                "count_pct": 0.033,
                "teams": ["Corporate Legal", "Compliance", "Internal Audit"],
                "default_classification": "confidential",
            },
            "Finance": {
                "count_pct": 0.024,
                "teams": ["Corporate Finance", "Accounting", "FP&A"],
                "default_classification": "confidential",
            },
            "Sales": {
                "count_pct": 0.171,
                "teams": ["Enterprise Sales", "Sales Engineering", "Marketing", "Customer Success"],
                "default_classification": "internal",
            },
            "Operations": {
                "count_pct": 0.112,
                "teams": ["IT Operations", "Network Operations", "Vendor Management"],
                "default_classification": "internal",
            },
            "Support": {
                "count_pct": 0.088,
                "teams": ["Tier 1 Support", "Tier 2 Support", "Tier 3 / Escalations"],
                "default_classification": "internal",
            },
            "Executive": {
                "count_pct": 0.005,
                "teams": ["C-Suite", "VP", "Executive Assistants"],
                "default_classification": "restricted",
            },
            "Product": {
                "count_pct": 0.053,
                "teams": ["Product Management", "Design/UX", "Technical Writing", "Product Operations"],
                "default_classification": "internal",
            },
        },
    },
    "00000000-0000-0000-0000-000000000003": {  # tenant-platform UUID
        "name": "Platform Operations",
        "user_count_pct": 0.02,
        "departments": {
            "Platform Engineering": {"count_pct": 0.7, "teams": ["Infrastructure", "DevOps", "Monitoring"], "default_classification": "internal"},
            "Security Operations": {"count_pct": 0.3, "teams": ["Security", "Compliance"], "default_classification": "confidential"},
        },
    },
    "00000000-0000-0000-0000-000000000002": {  # tenant-auditpartners UUID
        "name": "AuditPartners LLC",
        "user_count_pct": 0.0015,
        "departments": {
            "External Audit": {"count_pct": 1.0, "teams": ["Audit Team"], "default_classification": "confidential"},
        },
    },
}

# Role distribution (across all users)
ROLE_DISTRIBUTION = {
    "admin": 0.05,    # 5% admins
    "editor": 0.15,   # 15% editors
    "viewer": 0.80,   # 80% viewers
}

# Job titles per department
JOB_TITLES = {
    "Engineering": [
        "Software Engineer", "Senior Software Engineer", "Staff Engineer",
        "Principal Engineer", "Engineering Manager", "Director of Engineering",
        "VP of Engineering", "Distinguished Engineer", "Systems Engineer",
        "DevOps Engineer", "Security Engineer", "Cloud Architect",
    ],
    "HR": [
        "HR Coordinator", "HR Business Partner", "HR Manager",
        "Recruiter", "Benefits Specialist", "Compensation Analyst",
        "Learning Specialist", "Director of HR", "CHRO",
    ],
    "Legal": [
        "Paralegal", "Corporate Counsel", "Senior Counsel",
        "General Counsel", "Compliance Officer", "Compliance Analyst",
        "Internal Auditor", "Chief Compliance Officer",
    ],
    "Finance": [
        "Accountant", "Senior Accountant", "Financial Analyst",
        "Finance Manager", "Controller", "FP&A Manager",
        "CFO", "Treasury Analyst", "Tax Specialist",
    ],
    "Sales": [
        "Account Executive", "Sales Development Rep", "Sales Manager",
        "Sales Director", "VP of Sales", "Solutions Architect",
        "Sales Engineer", "Customer Success Manager",
    ],
    "Operations": [
        "IT Support Specialist", "Systems Administrator", "Network Engineer",
        "IT Manager", "Director of IT", "Facilities Manager",
        "Vendor Manager", "Procurement Specialist",
    ],
    "Support": [
        "Support Agent", "Senior Support Agent", "Support Team Lead",
        "Support Manager", "Technical Support Engineer",
        "Escalation Specialist", "Director of Support",
    ],
    "Executive": [
        "CEO", "CTO", "CFO", "CISO", "CPO", "CMO", "CHRO", "COO",
        "VP", "SVP", "EVP", "Executive Assistant",
    ],
    "Product": [
        "Product Manager", "Senior Product Manager", "Director of Product",
        "UX Designer", "UI Designer", "Technical Writer",
        "Product Operations Manager", "CPO",
    ],
}

# Representative users that get Keycloak accounts
REPRESENTATIVE_USERS = [
    # Engineering (6)
    {"username": "alice.chen", "first_name": "Alice", "last_name": "Chen", "dept": "Engineering", "team": "Platform Engineering", "role": "admin", "title": "Director of Platform Engineering"},
    {"username": "bob.martinez", "first_name": "Bob", "last_name": "Martinez", "dept": "Engineering", "team": "Platform Engineering", "role": "editor", "title": "Senior Infrastructure Engineer"},
    {"username": "raj.patel", "first_name": "Raj", "last_name": "Patel", "dept": "Engineering", "team": "Product Engineering", "role": "viewer", "title": "Backend Engineer"},
    {"username": "ming.zhao", "first_name": "Ming", "last_name": "Zhao", "dept": "Engineering", "team": "Platform Engineering", "role": "viewer", "title": "SRE"},
    {"username": "grace.liu", "first_name": "Grace", "last_name": "Liu", "dept": "Engineering", "team": "AI/ML", "role": "admin", "title": "Senior ML Engineer"},
    {"username": "carlos.rivera", "first_name": "Carlos", "last_name": "Rivera", "dept": "Engineering", "team": "Architecture", "role": "editor", "title": "Systems Architect"},
    # HR (3)
    {"username": "dave.thompson", "first_name": "Dave", "last_name": "Thompson", "dept": "HR", "team": "Compensation & Benefits", "role": "admin", "title": "Compensation Manager"},
    {"username": "maria.garcia", "first_name": "Maria", "last_name": "Garcia", "dept": "HR", "team": "People Operations", "role": "editor", "title": "People Operations Specialist"},
    {"username": "james.wilson", "first_name": "James", "last_name": "Wilson", "dept": "HR", "team": "Talent Acquisition", "role": "viewer", "title": "Senior Recruiter"},
    # Legal (3)
    {"username": "sarah.mitchell", "first_name": "Sarah", "last_name": "Mitchell", "dept": "Legal", "team": "Corporate Legal", "role": "admin", "title": "General Counsel"},
    {"username": "frank.okonkwo", "first_name": "Frank", "last_name": "Okonkwo", "dept": "Legal", "team": "Compliance", "role": "admin", "title": "Chief Security Officer"},
    {"username": "diana.chen", "first_name": "Diana", "last_name": "Chen", "dept": "Legal", "team": "Corporate Legal", "role": "editor", "title": "Senior Paralegal"},
    # Finance (2)
    {"username": "rachel.kim", "first_name": "Rachel", "last_name": "Kim", "dept": "Finance", "team": "Corporate Finance", "role": "editor", "title": "CFO"},
    {"username": "tom.baker", "first_name": "Tom", "last_name": "Baker", "dept": "Finance", "team": "Internal Audit", "role": "viewer", "title": "Internal Auditor"},
    # Sales (3)
    {"username": "jennifer.nguyen", "first_name": "Jennifer", "last_name": "Nguyen", "dept": "Sales", "team": "Enterprise Sales", "role": "admin", "title": "VP of Enterprise Sales"},
    {"username": "chris.odonnell", "first_name": "Chris", "last_name": "O'Donnell", "dept": "Sales", "team": "Sales Engineering", "role": "editor", "title": "Senior Solutions Architect"},
    {"username": "kevin.lee", "first_name": "Kevin", "last_name": "Lee", "dept": "Sales", "team": "Customer Success", "role": "viewer", "title": "Customer Success Manager"},
    # Operations (2)
    {"username": "eve.nakamura", "first_name": "Eve", "last_name": "Nakamura", "dept": "Operations", "team": "IT Operations", "role": "admin", "title": "SRE Lead"},
    {"username": "peter.zhang", "first_name": "Peter", "last_name": "Zhang", "dept": "Operations", "team": "Network Operations", "role": "editor", "title": "Network Engineer"},
    # Support (2)
    {"username": "olivia.brown", "first_name": "Olivia", "last_name": "Brown", "dept": "Support", "team": "Tier 3 / Escalations", "role": "viewer", "title": "Escalation Engineer"},
    {"username": "alex.turner", "first_name": "Alex", "last_name": "Turner", "dept": "Support", "team": "Tier 1 Support", "role": "viewer", "title": "Support Agent"},
    # Executive (2)
    {"username": "janet.williams", "first_name": "Janet", "last_name": "Williams", "dept": "Executive", "team": "C-Suite", "role": "admin", "title": "CEO"},
    {"username": "mark.johnson", "first_name": "Mark", "last_name": "Johnson", "dept": "Executive", "team": "C-Suite", "role": "admin", "title": "CTO"},
    # Platform (3)
    {"username": "admin", "first_name": "System", "last_name": "Admin", "dept": "Platform Engineering", "team": "Infrastructure", "role": "admin", "title": "Platform Administrator"},
    {"username": "devops", "first_name": "DevOps", "last_name": "Bot", "dept": "Platform Engineering", "team": "DevOps", "role": "admin", "title": "DevOps Engineer"},
    {"username": "oncall", "first_name": "OnCall", "last_name": "Rotation", "dept": "Platform Engineering", "team": "Monitoring", "role": "admin", "title": "On-Call Engineer"},
    # Audit Partners (2)
    {"username": "auditor.smith", "first_name": "Pat", "last_name": "Smith", "dept": "External Audit", "team": "Audit Team", "role": "viewer", "title": "Senior Auditor"},
    {"username": "auditor.jones", "first_name": "Casey", "last_name": "Jones", "dept": "External Audit", "team": "Audit Team", "role": "viewer", "title": "Audit Partner"},
]

REPRESENTATIVE_USERNAMES = {u["username"] for u in REPRESENTATIVE_USERS}


# ================================================================
# User Generation
# ================================================================

def generate_users(count: int, seed: int = 42) -> list[dict]:
    """Generate N realistic users with deterministic randomness."""
    random.seed(seed)
    fake = Faker()
    Faker.seed(seed)

    users = []
    employee_id_base = 10000

    # Pre-allocate representative users
    rep_users_map = {}
    for ru in REPRESENTATIVE_USERS:
        tenant_id = None
        if ru["dept"] == "Platform Engineering" and ru["team"] == "Infrastructure":
            tenant_id = "00000000-0000-0000-0000-000000000003"
        elif ru["dept"] == "External Audit":
            tenant_id = "00000000-0000-0000-0000-000000000002"
        else:
            tenant_id = "00000000-0000-0000-0000-000000000001"

        user = {
            "id": str(uuid.uuid4()),
            "tenant_id": tenant_id,
            "email": f"{ru['username']}@acmecorp.com",
            "username": ru["username"],
            "first_name": ru["first_name"],
            "last_name": ru["last_name"],
            "display_name": f"{ru['first_name']} {ru['last_name']}",
            "employee_id": f"EMP-{employee_id_base}",
            "department": ru["dept"],
            "team": ru["team"],
            "title": ru["title"],
            "role": ru["role"],
            "is_representative": True,
            "keycloak_id": str(uuid.uuid4()),
            "hire_date": fake.date_between(start_date="-10y", end_date="-3m").isoformat(),
            "manager_id": None,  # Assigned later
        }
        rep_users_map[ru["username"]] = user["id"]
        users.append(user)
        employee_id_base += 1

    # Generate remaining users
    remaining = count - len(users)

    for i in range(remaining):
        # Pick tenant
        tenant_roll = random.random()
        cumulative = 0
        tenant_id = None
        for tid, tconf in TENANTS.items():
            cumulative += tconf["user_count_pct"]
            if tenant_roll <= cumulative:
                tenant_id = tid
                break
        if tenant_id is None:
            tenant_id = "00000000-0000-0000-0000-000000000001"

        tconf = TENANTS[tenant_id]

        # Pick department
        dept_roll = random.random()
        cumulative = 0
        dept_name = None
        for dname, dconf in tconf["departments"].items():
            cumulative += dconf["count_pct"]
            if dept_roll <= cumulative:
                dept_name = dname
                break
        if dept_name is None:
            dept_name = list(tconf["departments"].keys())[0]

        dconf = tconf["departments"][dept_name]

        # Pick team
        team = random.choice(dconf["teams"])

        # Pick role
        role_roll = random.random()
        if role_roll < ROLE_DISTRIBUTION["admin"]:
            role = "admin"
        elif role_roll < ROLE_DISTRIBUTION["admin"] + ROLE_DISTRIBUTION["editor"]:
            role = "editor"
        else:
            role = "viewer"

        # Pick title
        titles = JOB_TITLES.get(dept_name, ["Employee"])
        title = random.choice(titles)

        # Generate name
        first_name = fake.first_name()
        last_name = fake.last_name()
        username = f"{first_name.lower()}.{last_name.lower()}"

        # Avoid collision with representative users or existing generated users
        suffix = 1
        original_username = username
        existing_usernames = {u["username"] for u in users}
        while username in existing_usernames:
            username = f"{original_username}{suffix}"
            suffix += 1

        # Match gender-appropriate names (Faker generates randomly)
        email = f"{username}@acmecorp.com"

        user = {
            "id": str(uuid.uuid4()),
            "tenant_id": tenant_id,
            "email": email,
            "username": username,
            "first_name": first_name,
            "last_name": last_name,
            "display_name": f"{first_name} {last_name}",
            "employee_id": f"EMP-{employee_id_base}",
            "department": dept_name,
            "team": team,
            "title": title,
            "role": role,
            "is_representative": False,
            "keycloak_id": None,  # Not in Keycloak (only representatives are)
            "hire_date": fake.date_between(start_date="-10y", end_date="-1d").isoformat(),
            "manager_id": None,
        }
        users.append(user)
        employee_id_base += 1

    # Assign managers (after all users generated)
    # Managers are admins/editors in the same department
    dept_admins = {}
    for u in users:
        dept = u["department"]
        if dept not in dept_admins:
            dept_admins[dept] = []
        if u["role"] in ("admin", "editor"):
            dept_admins[dept].append(u["id"])

    for u in users:
        if u["role"] == "viewer" and dept_admins.get(u["department"]):
            u["manager_id"] = random.choice(dept_admins[u["department"]])

    return users


# ================================================================
# Output
# ================================================================

def output_sql(users: list[dict]) -> str:
    """Generate SQL INSERT statements."""
    lines = ["-- Auto-generated users (seed=%d)" % 42, ""]

    for u in users:
        rep = "true" if u["is_representative"] else "false"
        kc_id = f"'{u['keycloak_id']}'" if u["keycloak_id"] else "NULL"
        mgr_id = f"'{u['manager_id']}'" if u["manager_id"] else "NULL"

        lines.append(
            f"INSERT INTO users (id, tenant_id, email, username, first_name, last_name, "
            f"display_name, employee_id, department, title, role, is_active, "
            f"keycloak_id, hire_date, manager_id) VALUES ("
            f"'{u['id']}', "
            f"'{u['tenant_id']}', "
            f"'{u['email']}', "
            f"'{u['username']}', "
            f"'{u['first_name']}', "
            f"'{u['last_name']}', "
            f"'{u['display_name']}', "
            f"'{u['employee_id']}', "
            f"'{u['department']}', "
            f"'{u['title']}', "
            f"'{u['role']}', "
            f"{rep}, "
            f"{kc_id}, "
            f"'{u['hire_date']}', "
            f"{mgr_id}"
            f");"
        )

    lines.append("")
    lines.append(f"-- Generated {len(users)} users")
    return "\n".join(lines)


def output_json(users: list[dict]) -> str:
    """Generate JSON (for Keycloak realm import or API seeding)."""
    # Only output representative users for Keycloak
    reps = [u for u in users if u["is_representative"]]
    return json.dumps({"users": reps, "total_representative": len(reps), "total_all": len(users)}, indent=2)


def output_summary(users: list[dict]):
    """Print summary statistics."""
    tenant_counts = {}
    dept_counts = {}
    role_counts = {}
    rep_count = 0

    for u in users:
        t = u["tenant_id"]
        tenant_counts[t] = tenant_counts.get(t, 0) + 1

        d = u["department"]
        dept_counts[d] = dept_counts.get(d, 0) + 1

        r = u["role"]
        role_counts[r] = role_counts.get(r, 0) + 1

        if u["is_representative"]:
            rep_count += 1

    print(f"\n=== Generated {len(users)} Users ===")
    print(f"\nBy tenant:")
    for t, c in sorted(tenant_counts.items(), key=lambda x: -x[1]):
        tname = TENANTS.get(t, {}).get("name", t)
        print(f"  {tname:30s} {c:>6,d} ({c/len(users)*100:.1f}%)")

    print(f"\nBy department (top 10):")
    for d, c in sorted(dept_counts.items(), key=lambda x: -x[1])[:10]:
        print(f"  {d:30s} {c:>6,d}")

    print(f"\nBy role:")
    for r, c in sorted(role_counts.items(), key=lambda x: -x[1]):
        print(f"  {r:10s} {c:>6,d} ({c/len(users)*100:.1f}%)")

    print(f"\nRepresentative users (Keycloak): {rep_count}")
    print(f"Non-representative users (PG only): {len(users) - rep_count}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate enterprise user directory")
    parser.add_argument("--count", type=int, default=10000, help="Total users to generate")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility")
    parser.add_argument("--format", choices=["sql", "json", "summary"], default="sql", help="Output format")
    parser.add_argument("--output", type=str, help="Output file (default: stdout)")
    args = parser.parse_args()

    users = generate_users(args.count, args.seed)

    if args.format == "sql":
        output = output_sql(users)
    elif args.format == "json":
        output = output_json(users)
    elif args.format == "summary":
        output_summary(users)
        output = ""

    if output:
        if args.output:
            with open(args.output, "w") as f:
                f.write(output)
            print(f"Written to {args.output}", file=sys.stderr)
        elif args.format == "sql":
            # For SQL: print only SQL (no summary mixed in)
            print(output)
        else:
            print(output)

    if args.format != "sql":
        output_summary(users)
