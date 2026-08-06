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

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE = "https://api.deepseek.com/v1"
MODEL = os.getenv("CHAT_MODEL", "deepseek-v4-pro")
MAX_COMPACTION_TOKENS = 5000
KEEP_RECENT_TURNS = 6

# In-memory store (production: PostgreSQL)
_store: dict[str, dict] = {}
_messages: dict[str, list[dict]] = {}


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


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


@router.post("/conversations")
async def create_conversation(req: CreateConversationRequest):
    conv_id = str(uuid.uuid4())
    _store[conv_id] = {
        "id": conv_id,
        "title": req.title,
        "message_count": 0,
        "total_tokens": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _messages[conv_id] = []
    return _store[conv_id]


@router.get("/conversations")
async def list_conversations():
    convs = sorted(_store.values(), key=lambda c: c["updated_at"], reverse=True)
    return {"items": convs, "total": len(convs)}


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str):
    if conv_id not in _store:
        raise HTTPException(404, "Conversation not found")
    return {**_store[conv_id], "messages": _messages.get(conv_id, [])}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    _store.pop(conv_id, None)
    _messages.pop(conv_id, None)
    return {"status": "deleted"}


@router.post("/conversations/{conv_id}/messages")
async def send_message(conv_id: str, req: SendMessageRequest):
    if conv_id not in _store:
        raise HTTPException(404, "Conversation not found")

    msg_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    # Save user message
    _messages.setdefault(conv_id, []).append({
        "id": str(uuid.uuid4()), "role": "user", "content": req.content, "created_at": now,
    })

    # Generate via the RAG pipeline so answers are grounded in retrieved docs.
    ctx = get_context()
    tenant_id = _ctx_tenant_id(ctx)
    pipeline = get_pipeline()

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

    # Save assistant message
    assistant_msg = {
        "id": msg_id, "role": "assistant", "content": result.answer,
        "citations": citations, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _messages[conv_id].append(assistant_msg)

    # Update conversation
    _store[conv_id]["message_count"] = len(_messages[conv_id])
    _store[conv_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
    _store[conv_id]["total_tokens"] += _estimate_tokens(req.content + result.answer)

    # Update title from first message
    if _store[conv_id]["message_count"] <= 2:
        _store[conv_id]["title"] = req.content[:60] + ("..." if len(req.content) > 60 else "")

    return {**assistant_msg, "metadata": {"latency_ms": round(latency_ms, 2), "compacted": False}}


@router.post("/conversations/{conv_id}/messages/stream")
async def send_message_stream(conv_id: str, req: SendMessageRequest):
    if conv_id not in _store:
        raise HTTPException(404, "Conversation not found")

    now = datetime.now(timezone.utc).isoformat()
    _messages.setdefault(conv_id, []).append({
        "id": str(uuid.uuid4()), "role": "user", "content": req.content, "created_at": now,
    })

    ctx = get_context()
    tenant_id = _ctx_tenant_id(ctx)
    pipeline = get_pipeline()

    msg_id = str(uuid.uuid4())

    async def event_stream() -> AsyncGenerator[dict, None]:
        full_response = ""
        token_idx = 0
        try:
            # Run the full RAG pipeline first, then stream the answer word-by-word
            # so the UI keeps the live-typing feel without changing the protocol.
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

            # Stream answer tokens (word-by-word)
            words = full_response.split(" ")
            for i, word in enumerate(words):
                token = word + (" " if i < len(words) - 1 else "")
                yield {"event": "token", "data": json.dumps({"token": token, "index": token_idx})}
                token_idx += 1

            assistant_msg = {
                "id": msg_id, "role": "assistant", "content": full_response,
                "citations": citations, "created_at": datetime.now(timezone.utc).isoformat(),
            }
            _messages[conv_id].append(assistant_msg)
            _store[conv_id]["message_count"] = len(_messages[conv_id])
            _store[conv_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
            if _store[conv_id]["message_count"] <= 2:
                _store[conv_id]["title"] = req.content[:60] + ("..." if len(req.content) > 60 else "")

            yield {"event": "done", "data": json.dumps({
                "message_id": msg_id,
                "total_tokens": token_idx,
                "citations": citations,
            })}
        except Exception as e:
            logger.exception("Chat stream failed")
            yield {"event": "error", "data": json.dumps({"message": str(e)})}

    return EventSourceResponse(event_stream())


def _build_context(conv_id: str, current_query: str) -> tuple[str, bool]:
    """Build LLM context with compaction if conversation is too long."""
    msgs = _messages.get(conv_id, [])
    compacted = False

    # Count tokens in all messages
    total = sum(_estimate_tokens(m["content"]) for m in msgs)

    if total > MAX_COMPACTION_TOKENS:
        # Keep last KEEP_RECENT_TURNS, compact the rest
        recent = msgs[-KEEP_RECENT_TURNS * 2:]  # user+assistant pairs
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

    # No compaction needed
    context = "You are Copilot, an enterprise AI assistant.\n\n"
    for m in msgs:
        role = "User" if m["role"] == "user" else "Assistant"
        context += f"{role}: {m['content']}\n\n"
    context += f"User: {current_query}\n\nAssistant:"
    return context, False


async def _generate_sync(prompt: str) -> str:
    import httpx
    async with httpx.AsyncClient(timeout=90.0) as client:
        resp = await client.post(
            f"{DEEPSEEK_BASE}/chat/completions",
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
            json={"model": MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.7, "max_tokens": 4096},
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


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
