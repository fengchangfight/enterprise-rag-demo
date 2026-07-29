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

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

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

    # Build context (with compaction)
    context, was_compacted = _build_context(conv_id, req.content)

    # Generate
    start = time.perf_counter()
    answer = await _generate_sync(context)
    latency_ms = (time.perf_counter() - start) * 1000

    # Save assistant message
    assistant_msg = {
        "id": msg_id, "role": "assistant", "content": answer,
        "citations": [], "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _messages[conv_id].append(assistant_msg)

    # Update conversation
    _store[conv_id]["message_count"] = len(_messages[conv_id])
    _store[conv_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
    _store[conv_id]["total_tokens"] += _estimate_tokens(req.content + answer)

    # Update title from first message
    if _store[conv_id]["message_count"] <= 2:
        _store[conv_id]["title"] = req.content[:60] + ("..." if len(req.content) > 60 else "")

    return {**assistant_msg, "metadata": {"latency_ms": round(latency_ms, 2), "compacted": was_compacted}}


@router.post("/conversations/{conv_id}/messages/stream")
async def send_message_stream(conv_id: str, req: SendMessageRequest):
    if conv_id not in _store:
        raise HTTPException(404, "Conversation not found")

    now = datetime.now(timezone.utc).isoformat()
    _messages.setdefault(conv_id, []).append({
        "id": str(uuid.uuid4()), "role": "user", "content": req.content, "created_at": now,
    })

    context, was_compacted = _build_context(conv_id, req.content)

    msg_id = str(uuid.uuid4())

    async def event_stream() -> AsyncGenerator[dict, None]:
        full_response = ""
        token_idx = 0
        try:
            async for part in _generate_stream(context):
                if "thinking" in part:
                    yield {"event": "thinking", "data": json.dumps({"token": part["thinking"]})}
                    continue
                full_response += part["token"]
                yield {"event": "token", "data": json.dumps({"token": part["token"], "index": token_idx})}
                token_idx += 1

            assistant_msg = {
                "id": msg_id, "role": "assistant", "content": full_response,
                "citations": [], "created_at": datetime.now(timezone.utc).isoformat(),
            }
            _messages[conv_id].append(assistant_msg)
            _store[conv_id]["message_count"] = len(_messages[conv_id])
            _store[conv_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
            if _store[conv_id]["message_count"] <= 2:
                _store[conv_id]["title"] = req.content[:60] + ("..." if len(req.content) > 60 else "")

            yield {"event": "done", "data": json.dumps({
                "message_id": msg_id,
                "total_tokens": token_idx,
                "compacted": was_compacted,
            })}
        except Exception as e:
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


async def _generate_stream(prompt: str) -> AsyncGenerator[str, None]:
    import httpx
    async with httpx.AsyncClient(timeout=120.0) as client:
        async with client.stream(
            "POST", f"{DEEPSEEK_BASE}/chat/completions",
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
            json={"model": MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.7, "max_tokens": 4096, "stream": True},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.startswith("data: ") and line[6:] not in ("[DONE]", ""):
                    try:
                        chunk = json.loads(line[6:])
                        delta = chunk.get("choices", [{}])[0].get("delta", {})
                        # Reasoning models (e.g. deepseek-v4-pro) stream the chain of
                        # thought as reasoning_content before the actual answer.
                        # Forward both so the UI can show live progress instead of
                        # a long silent wait followed by the whole answer at once.
                        reasoning = delta.get("reasoning_content") or ""
                        content = delta.get("content") or ""
                        if reasoning:
                            yield {"thinking": reasoning}
                        if content:
                            yield {"token": content}
                    except (json.JSONDecodeError, KeyError, IndexError):
                        continue
