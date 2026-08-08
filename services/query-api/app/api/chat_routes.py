"""
Copilot Chat API — multi-turn conversation with context compaction.

Endpoints:
  POST   /api/v1/chat/conversations            Create conversation
  GET    /api/v1/chat/conversations            List conversations
  GET    /api/v1/chat/conversations/{id}       Get conversation + messages
  DELETE /api/v1/chat/conversations/{id}       Delete conversation
  POST   /api/v1/chat/conversations/{id}/messages       Send message (sync)
  POST   /api/v1/chat/conversations/{id}/messages/stream Send + stream (SSE)
"""

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator
from uuid import UUID

import asyncpg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from ..log_utils import get_context
from ..models.schemas import QueryRequest
from .routes import get_pipeline

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

POSTGRES_URL = os.getenv(
    "POSTGRES_URL",
    "postgresql://ragadmin:changeme_rag_2024@postgres:5432/ragpipeline",
)
_pg_pool: asyncpg.Pool | None = None


async def _get_pg_pool() -> asyncpg.Pool:
    global _pg_pool
    if _pg_pool is None:
        _pg_pool = await asyncpg.create_pool(POSTGRES_URL, min_size=1, max_size=5)
    return _pg_pool


async def _ensure_tables():
    """Create chat tables if they don't exist (idempotent, multi-worker safe).

    Uses pg_catalog.pg_class (relkind='r') to check for a proper table —
    not the auto-created composite type that shares the name. A stale TYPE
    from a failed prior run is dropped before creation.
    """
    pool = await _get_pg_pool()
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(1234567890)")
        try:
            exists = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relname = 'chat_conversations'
                      AND c.relkind  = 'r'
                      AND n.nspname  = 'public'
                )
            """)
            if not exists:
                # Stale composite type from a failed prior run blocks CREATE TABLE.
                await conn.execute("DROP TYPE IF EXISTS chat_conversations CASCADE")
                await conn.execute("DROP TYPE IF EXISTS chat_messages CASCADE")

                await conn.execute("""
                    CREATE TABLE chat_conversations (
                        id UUID PRIMARY KEY,
                        title VARCHAR(255) NOT NULL DEFAULT 'New Chat',
                        message_count INTEGER NOT NULL DEFAULT 0,
                        total_tokens BIGINT NOT NULL DEFAULT 0,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                await conn.execute("""
                    CREATE TABLE chat_messages (
                        id UUID PRIMARY KEY,
                        conversation_id UUID NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
                        role VARCHAR(20) NOT NULL CHECK (role IN ('user', 'assistant')),
                        content TEXT NOT NULL,
                        citations JSONB DEFAULT '[]',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                await conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_chat_messages_conv
                    ON chat_messages(conversation_id, created_at)
                """)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(1234567890)")
    logger.info("Chat tables ready")


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _enrich_citations(citations: list[dict]) -> list[dict]:
    """Fetch source_type/source_ref/nextcloud_file_id for each citation from PostgreSQL."""
    if not citations:
        return citations
    doc_ids = list({UUID(c["doc_id"]) for c in citations})
    try:
        pool = await _get_pg_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, source_type, source_ref, metadata->>'nextcloud_file_id' AS nextcloud_file_id, metadata->>'url' AS url FROM documents WHERE id = ANY($1)",
                doc_ids,
            )
        doc_meta = {
            str(r["id"]): (r["source_type"], r["source_ref"], r["nextcloud_file_id"], r["url"])
            for r in rows
        }
        for c in citations:
            source_type, source_ref, file_id, url = doc_meta.get(str(c["doc_id"]), (None, None, None, None))
            c["source_type"] = source_type
            c["source_ref"] = source_ref
            c["nextcloud_file_id"] = file_id
            c["url"] = url
    except Exception as exc:
        logger.warning("Failed to enrich citations: %s", exc)
    return citations


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _ctx_tenant_id(ctx) -> UUID:
    """Resolve tenant_id from request context, falling back to the POC tenant."""
    default = UUID("00000000-0000-0000-0000-000000000001")
    if ctx is None:
        return default
    tenant_id = getattr(ctx, "tenant_id", None)
    if not tenant_id or tenant_id in ("unknown", ""):
        return default
    try:
        return UUID(tenant_id)
    except ValueError:
        return default


def _conv_row_to_dict(row) -> dict:
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "message_count": row["message_count"],
        "total_tokens": row["total_tokens"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


def _msg_row_to_dict(row) -> dict:
    citations = row["citations"] or []
    if isinstance(citations, str):
        citations = json.loads(citations)
    return {
        "id": str(row["id"]),
        "role": row["role"],
        "content": row["content"],
        "citations": citations,
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


# ── Request / Response models ──────────────────────────────────────────────────

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE = "https://api.deepseek.com/v1"
MODEL = os.getenv("CHAT_MODEL", "deepseek-v4-pro")
MAX_COMPACTION_TOKENS = 5000
KEEP_RECENT_TURNS = 6


class CreateConversationRequest(BaseModel):
    title: str = "New Chat"

class SendMessageRequest(BaseModel):
    content: str

class MessageResponse(BaseModel):
    id: str
    role: str
    content: str
    citations: list[dict] = []
    created_at: str


# ── Conversation CRUD ──────────────────────────────────────────────────────────

@router.post("/conversations")
async def create_conversation(req: CreateConversationRequest):
    pool = await _get_pg_pool()
    conv_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO chat_conversations (id, title, created_at, updated_at)
               VALUES ($1, $2, $3, $3) RETURNING *""",
            conv_id, req.title, now,
        )
    return _conv_row_to_dict(row)


@router.get("/conversations")
async def list_conversations():
    pool = await _get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM chat_conversations ORDER BY updated_at DESC"
        )
    return {"items": [_conv_row_to_dict(r) for r in rows], "total": len(rows)}


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str):
    pool = await _get_pg_pool()
    async with pool.acquire() as conn:
        conv = await conn.fetchrow(
            "SELECT * FROM chat_conversations WHERE id = $1", UUID(conv_id)
        )
        if not conv:
            raise HTTPException(404, "Conversation not found")
        msgs = await conn.fetch(
            "SELECT * FROM chat_messages WHERE conversation_id = $1 ORDER BY created_at",
            UUID(conv_id),
        )
    return {**_conv_row_to_dict(conv), "messages": [_msg_row_to_dict(m) for m in msgs]}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    pool = await _get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM chat_conversations WHERE id = $1", UUID(conv_id)
        )
        if result == "DELETE 0":
            raise HTTPException(404, "Conversation not found")
    return {"status": "deleted"}


# ── Send message (sync) ────────────────────────────────────────────────────────

@router.post("/conversations/{conv_id}/messages")
async def send_message(conv_id: str, req: SendMessageRequest):
    pool = await _get_pg_pool()
    ctx = get_context()
    tenant_id = _ctx_tenant_id(ctx)
    pipeline = get_pipeline()

    async with pool.acquire() as conn:
        # Verify conversation exists
        conv = await conn.fetchrow(
            "SELECT * FROM chat_conversations WHERE id = $1", UUID(conv_id)
        )
        if not conv:
            raise HTTPException(404, "Conversation not found")

        now = datetime.now(timezone.utc)

        # Save user message
        await conn.execute(
            """INSERT INTO chat_messages (id, conversation_id, role, content, created_at)
               VALUES ($1, $2, 'user', $3, $4)""",
            uuid.uuid4(), UUID(conv_id), req.content, now,
        )

    # Generate via the RAG pipeline
    start = time.perf_counter()
    result = await pipeline.execute(QueryRequest(
        tenant_id=tenant_id,
        query=req.content,
        user_groups=ctx.user_groups if ctx else [],
    ))
    latency_ms = (time.perf_counter() - start) * 1000

    citations = [
        {
            "index": c.index,
            "chunk_id": str(c.chunk_id),
            "doc_id": str(c.doc_id),
            "title": c.title,
            "snippet": c.content_snippet,
            "score": c.relevance_score,
            "page_number": c.page_number,
        }
        for c in (result.citations or [])
    ]
    citations = await _enrich_citations(citations)

    msg_id = uuid.uuid4()
    now2 = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        # Save assistant message
        await conn.execute(
            """INSERT INTO chat_messages (id, conversation_id, role, content, citations, created_at)
               VALUES ($1, $2, 'assistant', $3, $4::jsonb, $5)""",
            msg_id, UUID(conv_id), result.answer, json.dumps(citations), now2,
        )

        # Update conversation metadata
        msg_count = await conn.fetchval(
            "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", UUID(conv_id)
        )
        total_tokens = _estimate_tokens(req.content + result.answer)
        title = conv["title"]
        if msg_count <= 2:
            title = req.content[:60] + ("..." if len(req.content) > 60 else "")

        await conn.execute(
            """UPDATE chat_conversations
               SET message_count = $1, total_tokens = total_tokens + $2,
                   title = $3, updated_at = $4
               WHERE id = $5""",
            msg_count, total_tokens, title, now2, UUID(conv_id),
        )

    assistant_msg = {
        "id": str(msg_id), "role": "assistant", "content": result.answer,
        "citations": citations, "created_at": now2.isoformat(),
    }
    return {**assistant_msg, "metadata": {"latency_ms": round(latency_ms, 2), "compacted": False}}


# ── Send message (SSE stream) ──────────────────────────────────────────────────

@router.post("/conversations/{conv_id}/messages/stream")
async def send_message_stream(conv_id: str, req: SendMessageRequest):
    pool = await _get_pg_pool()
    ctx = get_context()
    tenant_id = _ctx_tenant_id(ctx)
    pipeline = get_pipeline()

    async with pool.acquire() as conn:
        conv = await conn.fetchrow(
            "SELECT * FROM chat_conversations WHERE id = $1", UUID(conv_id)
        )
        if not conv:
            raise HTTPException(404, "Conversation not found")

        now = datetime.now(timezone.utc)
        await conn.execute(
            """INSERT INTO chat_messages (id, conversation_id, role, content, created_at)
               VALUES ($1, $2, 'user', $3, $4)""",
            uuid.uuid4(), UUID(conv_id), req.content, now,
        )

    msg_id = uuid.uuid4()

    async def event_stream() -> AsyncGenerator[dict, None]:
        full_response = ""
        token_idx = 0
        try:
            result = await pipeline.execute(QueryRequest(
                tenant_id=tenant_id,
                query=req.content,
                user_groups=ctx.user_groups if ctx else [],
            ))
            full_response = result.answer

            citations = [
                {
                    "index": c.index,
                    "chunk_id": str(c.chunk_id),
                    "doc_id": str(c.doc_id),
                    "title": c.title,
                    "snippet": c.content_snippet,
                    "score": c.relevance_score,
                    "page_number": c.page_number,
                }
                for c in (result.citations or [])
            ]
            citations = await _enrich_citations(citations)

            # Stream answer tokens (word-by-word for live-typing feel)
            words = full_response.split(" ")
            for i, word in enumerate(words):
                token = word + (" " if i < len(words) - 1 else "")
                yield {"event": "token", "data": json.dumps({"token": token, "index": token_idx})}
                token_idx += 1

            now2 = datetime.now(timezone.utc)
            async with pool.acquire() as conn:
                await conn.execute(
                    """INSERT INTO chat_messages (id, conversation_id, role, content, citations, created_at)
                       VALUES ($1, $2, 'assistant', $3, $4::jsonb, $5)""",
                    msg_id, UUID(conv_id), full_response, json.dumps(citations), now2,
                )

                msg_count = await conn.fetchval(
                    "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = $1", UUID(conv_id)
                )
                title = conv["title"]
                if msg_count <= 2:
                    title = req.content[:60] + ("..." if len(req.content) > 60 else "")

                await conn.execute(
                    """UPDATE chat_conversations
                       SET message_count = $1, title = $2, updated_at = $3
                       WHERE id = $4""",
                    msg_count, title, now2, UUID(conv_id),
                )

            yield {"event": "done", "data": json.dumps({
                "message_id": str(msg_id),
                "total_tokens": token_idx,
                "citations": citations,
            })}
        except Exception as e:
            logger.exception("Chat stream failed")
            yield {"event": "error", "data": json.dumps({"message": str(e)})}

    return EventSourceResponse(event_stream())


# ── Context builder (used by LLM generation) ──────────────────────────────────

async def _build_context(conv_id: str, current_query: str) -> tuple[str, bool]:
    """Build LLM context with compaction if conversation is too long."""
    pool = await _get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT role, content FROM chat_messages WHERE conversation_id = $1 ORDER BY created_at",
            UUID(conv_id),
        )
    msgs = [{"role": r["role"], "content": r["content"]} for r in rows]
    compacted = False

    total = sum(_estimate_tokens(m["content"]) for m in msgs)

    if total > MAX_COMPACTION_TOKENS:
        recent = msgs[-KEEP_RECENT_TURNS * 2:]
        older = msgs[:-KEEP_RECENT_TURNS * 2]

        if older:
            summary_lines = []
            for m in older:
                role = "User" if m["role"] == "user" else "Assistant"
                snippet = m["content"][:200].replace("\n", " ")
                summary_lines.append(f"{role}: {snippet}")

            summary = "\n".join(summary_lines)
            compacted = True

            context = f"""You are Copilot, an enterprise AI assistant.
Earlier in this conversation:
{summary}

---
Recent conversation:
"""
            for m in recent:
                role = "User" if m["role"] == "user" else "Assistant"
                context += f"{role}: {m['content']}\n\n"

            context += f"User: {current_query}\n\nAssistant:"
            return context, True

    context = "You are Copilot, an enterprise AI assistant.\n\n"
    for m in msgs:
        role = "User" if m["role"] == "user" else "Assistant"
        context += f"{role}: {m['content']}\n\n"
    context += f"User: {current_query}\n\nAssistant:"
    return context, False
