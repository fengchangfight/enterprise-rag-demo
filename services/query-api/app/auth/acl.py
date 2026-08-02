"""
Local tag-based ACL filter for per-chunk authorization.

ACL model (OpenFGA was removed for this POC as overkill):
  - At crawl time, each chunk is tagged with acl_tags derived from the
    Nextcloud group folder it came from (e.g. "engineering", "legal").
    Tags land in PostgreSQL chunks.acl_tags and the Qdrant payload.
  - At query time, chunks are filtered locally against the user's groups.
    POC: groups come from the X-User-Groups header / QueryRequest.user_groups;
    production: they should come from Keycloak JWT claims.

Rules:
  - chunk without acl_tags       → visible to everyone
  - chunk with acl_tags          → visible iff the user's groups intersect the
    chunk's tags (OR logic). Tags may carry a "type:" prefix
    (e.g. "dept:engineering"); only the part after the colon is compared.
  - no user groups + ACL_ENABLED → fail-closed: only untagged chunks are visible
  - ACL_ENABLED=false            → ACL disabled, everything passes
"""

import logging
import os
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

ACL_ENABLED = os.getenv("ACL_ENABLED", "true").lower() == "true"


def _normalize_group(group: str) -> str:
    """Strip a "type:" prefix (e.g. "dept:engineering" → "engineering")."""
    group = group.strip()
    if ":" in group:
        group = group.split(":", 1)[1].strip()
    return group


class ACLFilter:
    """Local chunk filter: matches chunk acl_tags against the user's groups."""

    async def check_tenant_access(self, user_id: str, tenant_id: UUID) -> bool:
        """Tenant-level access check.

        Always True for this POC: tenant-level authorization is out of scope
        for the current phase. Kept so callers don't need to change.
        """
        return True

    async def filter_chunks(
        self,
        user_id: str,
        chunks: list[Any],
        user_groups: list[str] | None = None,
    ) -> list[Any]:
        """
        Filter chunks by ACL tags: remove any chunk the user cannot read.

        A chunk is visible when it has no acl_tags, or when at least one of
        its tags matches one of the user's groups. With no user groups and
        ACL_ENABLED, this is fail-closed: only untagged chunks pass.
        """
        if not chunks:
            return []

        if not ACL_ENABLED:
            return chunks

        groups = {_normalize_group(g) for g in (user_groups or []) if g and g.strip()}

        authorized = []
        denied_count = 0

        for chunk in chunks:
            acl_tags = getattr(chunk, "acl_tags", []) or []

            if not acl_tags:
                # Untagged chunks are visible to everyone
                authorized.append(chunk)
                continue

            chunk_tags = {_normalize_group(t) for t in acl_tags}
            if groups & chunk_tags:
                authorized.append(chunk)
            else:
                denied_count += 1
                logger.debug(
                    "ACL denied chunk %s for user %s",
                    getattr(chunk, "chunk_id", "?"),
                    user_id,
                )

        if denied_count > 0:
            logger.info(
                "ACL filter: denied %d/%d chunks for user %s",
                denied_count,
                len(chunks),
                user_id,
            )

        return authorized

    async def close(self):
        """No-op: no external resources to release (kept for callers)."""
        return None
