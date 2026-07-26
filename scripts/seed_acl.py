"""
Seed OpenFGA with ACL tuples for 10,000 users, 3 tenants, 8 divisions, 40+ teams.

Usage:
  docker compose run --rm acl-seeder python /app/seed_acl.py \
    --openfga-url http://openfga:8080 --users-count 10000

Generates:
  - User → group membership tuples
  - Group → tenant tuples
  - Document → group/classification tuples
  ~200,000+ tuples total
"""

import argparse
import json
import random
import sys
import uuid
from typing import Any

import httpx

# ================================================================
# Configuration
# ================================================================

TENANT_IDS = [
    "00000000-0000-0000-0000-000000000001",  # AcmeCorp
    "00000000-0000-0000-0000-000000000002",  # AuditPartners
    "00000000-0000-0000-0000-000000000003",  # Platform
]

# User counts per tenant (must match generate_users.py distribution)
TENANT_USER_COUNTS = {
    "00000000-0000-0000-0000-000000000001": 8500,
    "00000000-0000-0000-0000-000000000002": 15,
    "00000000-0000-0000-0000-000000000003": 200,
}

ROLE_DISTRIBUTION = {"admin": 0.05, "editor": 0.15, "viewer": 0.80}


def generate_tuples(users_count: int, seed: int = 42) -> list[dict[str, Any]]:
    """Generate all OpenFGA write tuples."""
    random.seed(seed)
    tuples = []
    user_ids = [str(uuid.uuid4()) for _ in range(users_count)]
    tenant_users: dict[str, list[str]] = {tid: [] for tid in TENANT_IDS}

    # Assign users to tenants
    cumulative = 0
    for tid in TENANT_IDS:
        count = TENANT_USER_COUNTS.get(tid, 0)
        tenant_users[tid] = user_ids[cumulative:cumulative + count]
        cumulative += count

    # For remaining users, assign to AcmeCorp
    remaining = user_ids[cumulative:]
    if remaining:
        tenant_users[TENANT_IDS[0]].extend(remaining)

    # 1. User → Tenant membership (viewer role by default)
    for tid, uids in tenant_users.items():
        for uid in uids:
            tuples.append({
                "user": f"user:{uid}",
                "relation": "viewer",
                "object": f"tenant:{tid}",
            })

    # 2. Role-based tuples (admin/editor subsets)
    for tid, uids in tenant_users.items():
        admins = random.sample(uids, max(1, int(len(uids) * ROLE_DISTRIBUTION["admin"])))
        editors_pool = [u for u in uids if u not in admins]
        editors = random.sample(editors_pool, max(1, int(len(uids) * ROLE_DISTRIBUTION["editor"])))

        for uid in admins:
            tuples.append({"user": f"user:{uid}", "relation": "admin", "object": f"tenant:{tid}"})
        for uid in editors:
            tuples.append({"user": f"user:{uid}", "relation": "editor", "object": f"tenant:{tid}"})

    # 3. User → Group membership (sample: not all users need explicit group tuples)
    # For POC: generate ~50,000 group membership tuples (5 per user avg)
    # Using predefined group IDs from 004-users-org.sql
    GROUP_IDS = [
        # Engineering teams
        "00000000-1000-4000-8000-000000000201",  # Infrastructure
        "00000000-1000-4000-8000-000000000202",  # SRE
        "00000000-1000-4000-8000-000000000203",  # DB Eng
        "00000000-1000-4000-8000-000000000204",  # Security Eng
        "00000000-1000-4000-8000-000000000301",  # Frontend
        "00000000-1000-4000-8000-000000000302",  # Backend
        "00000000-1000-4000-8000-000000000401",  # ML Platform
        "00000000-1000-4000-8000-000000000402",  # NLP
        # HR
        "00000000-1000-4000-8000-000000000501",  # Talent
        "00000000-1000-4000-8000-000000000503",  # Comp & Benefits
        # Legal
        "00000000-1000-4000-8000-000000000601",  # Corporate Legal
        "00000000-1000-4000-8000-000000000602",  # Compliance
        # Sales
        "00000000-1000-4000-8000-000000000701",  # Enterprise Sales
        "00000000-1000-4000-8000-000000000703",  # Marketing
        # Operations
        "00000000-1000-4000-8000-000000000801",  # IT Ops
        # Support
        "00000000-1000-4000-8000-000000000901",  # Tier 1
    ]

    acme_users = tenant_users[TENANT_IDS[0]]
    for uid in acme_users[:5000]:  # First 5000 users get group assignments
        # Assign to 1-3 groups
        num_groups = random.randint(1, 3)
        groups = random.sample(GROUP_IDS, num_groups)
        for gid in groups:
            tuples.append({
                "user": f"user:{uid}",
                "relation": "member",
                "object": f"group:{gid}",
            })

    # 4. Document ACL tuples (for ~500 seed documents)
    # Each document gets: classification + owner_group + optional viewer_groups
    classifications = ["public", "internal", "internal", "internal", "confidential", "confidential", "restricted"]
    # Weighted: 10% public, 50% internal, 25% confidential, 15% restricted
    doc_class_weights = [0.10, 0.50, 0.25, 0.15]
    doc_class_choices = ["public", "internal", "confidential", "restricted"]

    for i in range(500):
        doc_id = f"doc-seed-{i:04d}"
        # Classification
        cls = random.choices(doc_class_choices, weights=doc_class_weights, k=1)[0]
        tuples.append({
            "user": f"document:{doc_id}",
            "relation": "classification",
            "object": f"classification:{cls}",
        })

        # Owner group (random group)
        owner_group = random.choice(GROUP_IDS)
        tuples.append({
            "user": f"group:{owner_group}",
            "relation": "owner_group",
            "object": f"document:{doc_id}",
        })

        # Viewer groups (0-2 additional groups, for internal+ docs)
        if cls in ("internal", "confidential"):
            num_viewers = random.randint(0, 2)
            viewer_groups = random.sample([g for g in GROUP_IDS if g != owner_group], min(num_viewers, len(GROUP_IDS) - 1))
            for vg in viewer_groups:
                tuples.append({
                    "user": f"group:{vg}",
                    "relation": "viewer_groups",
                    "object": f"document:{doc_id}",
                })

        # Restricted docs: explicit viewer_users (1-5 named users)
        if cls == "restricted":
            num_viewers = random.randint(1, 5)
            viewers = random.sample(acme_users[:100], num_viewers)  # First 100 users are the "important" ones
            for vu in viewers:
                tuples.append({
                    "user": f"user:{vu}",
                    "relation": "viewer_users",
                    "object": f"document:{doc_id}",
                })

    return tuples


def write_to_openfga(tuples: list[dict], openfga_url: str, store_id: str, batch_size: int = 100):
    """Write tuples to OpenFGA in batches."""
    total = len(tuples)
    written = 0

    for i in range(0, total, batch_size):
        batch = tuples[i:i + batch_size]
        body = {"writes": {"tuple_keys": batch}}
        try:
            resp = httpx.post(
                f"{openfga_url}/stores/{store_id}/write",
                json=body,
                headers={"Content-Type": "application/json"},
                timeout=30.0,
            )
            if resp.status_code == 200:
                written += len(batch)
                print(f"  Written {written}/{total} tuples ({written/total*100:.1f}%)")
            else:
                print(f"  ERROR batch {i}: {resp.status_code} {resp.text[:200]}")
        except Exception as e:
            print(f"  ERROR batch {i}: {e}")

    print(f"\nDone. {written}/{total} tuples written.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--openfga-url", default="http://localhost:8082")
    parser.add_argument("--users-count", type=int, default=10000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-file", type=str, help="Write tuples to JSON file instead of API")
    args = parser.parse_args()

    print(f"Generating ACL tuples for {args.users_count} users...")
    tuples = generate_tuples(args.users_count, args.seed)

    # Count by type
    type_counts = {}
    for t in tuples:
        rel = t["relation"]
        type_counts[rel] = type_counts.get(rel, 0) + 1

    print(f"\nGenerated {len(tuples)} tuples:")
    for rel, count in sorted(type_counts.items(), key=lambda x: -x[1]):
        print(f"  {rel:20s} {count:>8,d}")

    if args.output_file:
        with open(args.output_file, "w") as f:
            json.dump({"tuples": tuples, "count": len(tuples)}, f, indent=2)
        print(f"\nWritten to {args.output_file}")
    else:
        # Get or create store
        try:
            resp = httpx.get(f"{args.openfga_url}/stores", timeout=10.0)
            stores = resp.json().get("stores", [])
            if stores:
                store_id = stores[0]["id"]
            else:
                resp = httpx.post(f"{args.openfga_url}/stores", json={"name": "ragpipeline"}, timeout=10.0)
                store_id = resp.json()["id"]
            print(f"Using OpenFGA store: {store_id}")
            write_to_openfga(tuples, args.openfga_url, store_id)
        except Exception as e:
            print(f"ERROR connecting to OpenFGA: {e}")
            print("Writing to acl_tuples.json instead...")
            with open("/app/acl_tuples.json", "w") as f:
                json.dump({"tuples": tuples, "count": len(tuples)}, f, indent=2)
