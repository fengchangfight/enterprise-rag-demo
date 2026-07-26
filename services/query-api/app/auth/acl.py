"""
OpenFGA ACL client for per-chunk authorization.
Batch-checks user access to documents and chunks before returning to LLM.

OpenFGA model (from infrastructure/openfga/authorization-model.json):
  - user: who is making the request
  - tenant: has admin/editor/viewer → can_query / can_ingest / can_manage
  - document: tenant + owner + viewer_dept → can_read / can_edit

Access flow:
  1. Check user can_query tenant (fast, once per request)
  2. For each retrieved chunk, check user can_read document
  3. Filter out unauthorized chunks
"""

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx

logger = logging.getLogger(__name__)

OPENFGA_URL = os.getenv("OPENFGA_URL", "http://localhost:8080")
OPENFGA_STORE_ID = os.getenv("OPENFGA_STORE_ID", "")
ACL_CACHE_TTL = int(os.getenv("ACL_CACHE_TTL", "60"))
ACL_ENABLED = os.getenv("ACL_ENABLED", "true").lower() == "true"


@dataclass
class ACLResult:
    user_id: str
    resource_type: str  # "tenant" | "document"
    resource_id: str
    relation: str        # "can_query" | "can_read"
    allowed: bool
    error: str | None = None


class ACLFilter:
    """Batch ACL checker using OpenFGA relationship-based access control."""

    def __init__(self):
        self.http = httpx.AsyncClient(timeout=10.0)
        self._cache: dict[str, tuple[float, bool]] = {}  # key → (expiry, allowed)
        self._store_id: str | None = None

    async def _ensure_store(self) -> str:
        """Get or create OpenFGA store ID."""
        if self._store_id:
            return self._store_id

        # Use configured store or get first available
        if OPENFGA_STORE_ID:
            self._store_id = OPENFGA_STORE_ID
            return self._store_id

        try:
            resp = await self.http.get(f"{OPENFGA_URL}/stores")
            if resp.status_code == 200:
                stores = resp.json().get("stores", [])
                if stores:
                    self._store_id = stores[0]["id"]
                    logger.info("Using OpenFGA store: %s", self._store_id)
                else:
                    logger.warning("No OpenFGA stores found; ACL disabled")
            else:
                logger.warning("OpenFGA unreachable; ACL disabled")
        except Exception as e:
            logger.warning("OpenFGA connection failed: %s; ACL disabled", e)

        return self._store_id or ""

    def _cache_key(self, user_id: str, relation: str, object_type: str, object_id: str) -> str:
        return f"{user_id}:{relation}:{object_type}:{object_id}"

    def _cache_get(self, key: str) -> bool | None:
        import time
        if key in self._cache:
            expiry, allowed = self._cache[key]
            if time.time() < expiry:
                return allowed
            del self._cache[key]
        return None

    def _cache_set(self, key: str, allowed: bool):
        import time
        self._cache[key] = (time.time() + ACL_CACHE_TTL, allowed)

    async def check(
        self,
        user_id: str,
        relation: str,
        object_type: str,
        object_id: str,
    ) -> ACLResult:
        """Check a single permission. Cached for ACL_CACHE_TTL seconds."""
        if not ACL_ENABLED:
            return ACLResult(user_id, object_type, object_id, relation, True)

        cache_key = self._cache_key(user_id, relation, object_type, object_id)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return ACLResult(user_id, object_type, object_id, relation, cached)

        store_id = await self._ensure_store()
        if not store_id:
            # ACL disabled: allow all
            return ACLResult(user_id, object_type, object_id, relation, True)

        try:
            body = {
                "tuple_key": {
                    "user": f"user:{user_id}",
                    "relation": relation,
                    "object": f"{object_type}:{object_id}",
                },
            }
            resp = await self.http.post(
                f"{OPENFGA_URL}/stores/{store_id}/check",
                json=body,
                headers={"Content-Type": "application/json"},
            )

            if resp.status_code == 200:
                allowed = resp.json().get("allowed", False)
                self._cache_set(cache_key, allowed)
                return ACLResult(user_id, object_type, object_id, relation, allowed)
            else:
                logger.warning(
                    "OpenFGA check failed: %s %s", resp.status_code, resp.text[:200]
                )
                # Fail-open for POC (production: fail-closed)
                self._cache_set(cache_key, True)
                return ACLResult(user_id, object_type, object_id, relation, True)

        except Exception as e:
            logger.error("OpenFGA check error: %s", e)
            # Fail-open for POC
            return ACLResult(
                user_id, object_type, object_id, relation, True, error=str(e)
            )

    async def check_tenant_access(self, user_id: str, tenant_id: UUID) -> bool:
        """Verify user can query documents in this tenant."""
        result = await self.check(
            user_id=user_id,
            relation="can_query",
            object_type="tenant",
            object_id=str(tenant_id),
        )
        return result.allowed

    async def filter_chunks(
        self,
        user_id: str,
        chunks: list[Any],
    ) -> list[Any]:
        """
        Batch-filter chunks: remove any chunk the user cannot read.
        Runs OpenFGA checks concurrently for up to 50 chunks at a time.
        """
        if not chunks:
            return []

        if not ACL_ENABLED:
            return chunks

        # Deduplicate by doc_id to minimize API calls
        unique_docs = {}
        for chunk in chunks:
            doc_id = str(getattr(chunk, "doc_id", ""))
            if doc_id and doc_id not in unique_docs:
                unique_docs[doc_id] = None

        # Check all unique documents in parallel (batch of 20)
        semaphore = asyncio.Semaphore(20)

        async def check_one(doc_id: str):
            async with semaphore:
                result = await self.check(
                    user_id=user_id,
                    relation="can_read",
                    object_type="document",
                    object_id=doc_id,
                )
                unique_docs[doc_id] = result.allowed

        await asyncio.gather(*[check_one(did) for did in unique_docs])

        # Also check acl_tags from chunk metadata
        authorized = []
        denied_count = 0

        for chunk in chunks:
            doc_id = str(getattr(chunk, "doc_id", ""))
            doc_allowed = unique_docs.get(doc_id, True)  # default allow if doc unknown

            # Check classification-level ACL via acl_tags
            acl_tags = getattr(chunk, "acl_tags", []) or []
            classification = getattr(chunk, "classification", "public")

            chunk_allowed = doc_allowed

            # If chunk has restrictive ACL tags, verify user has matching role
            if acl_tags:
                # Batch check at most 5 tags per chunk
                tag_checks = []
                for tag in acl_tags[:5]:
                    if ":" in tag:
                        obj_type, obj_id = tag.split(":", 1)
                        tag_checks.append(
                            self.check(
                                user_id=user_id,
                                relation="can_read",
                                object_type=obj_type,
                                object_id=obj_id,
                            )
                        )
                if tag_checks:
                    tag_results = await asyncio.gather(*tag_checks)
                    # User must have at least one matching tag (OR logic)
                    chunk_allowed = any(r.allowed for r in tag_results)

            if chunk_allowed:
                authorized.append(chunk)
            else:
                denied_count += 1
                logger.debug("ACL denied chunk %s for user %s", getattr(chunk, "chunk_id", "?"), user_id)

        if denied_count > 0:
            logger.info(
                "ACL filter: denied %d/%d chunks for user %s",
                denied_count,
                len(chunks),
                user_id,
            )

        return authorized

    async def write_tuple(
        self,
        user: str,
        relation: str,
        object_type: str,
        object_id: str,
    ):
        """Write an authorization tuple to OpenFGA. Called by indexer on ingestion."""
        if not ACL_ENABLED:
            return

        store_id = await self._ensure_store()
        if not store_id:
            return

        try:
            body = {
                "writes": {
                    "tuple_keys": [
                        {
                            "user": user,
                            "relation": relation,
                            "object": f"{object_type}:{object_id}",
                        }
                    ]
                }
            }
            resp = await self.http.post(
                f"{OPENFGA_URL}/stores/{store_id}/write",
                json=body,
                headers={"Content-Type": "application/json"},
            )
            if resp.status_code != 200:
                logger.warning("OpenFGA write failed: %s", resp.text[:200])
        except Exception as e:
            logger.error("OpenFGA write error: %s", e)

    async def close(self):
        await self.http.aclose()
