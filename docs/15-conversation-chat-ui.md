# 15 — Conversation & Chat UI Design

## Goal

Copilot-grade chat experience. Not a curl demo. Clean UI with multi-turn
conversation, streaming, citations, context management, and compaction.
Everything a real enterprise chat tool has at the interaction layer.

---

## UI Design

### Layout (Copilot-style)

```
┌──────────────────────┬──────────────────────────────────────────────┐
│  SIDEBAR (280px)     │  CHAT AREA                                    │
│                      │                                               │
│  ┌────────────────┐  │  ┌─────────────────────────────────────────┐ │
│  │ + New Chat     │  │  │ 👤 You: What's our data retention       │ │
│  └────────────────┘  │  │ policy for financial records?           │ │
│                      │  └─────────────────────────────────────────┘ │
│  📁 Today            │                                               │
│  ├─ Retention Q      │  ┌─────────────────────────────────────────┐ │
│  ├─ GDPR Audit       │  │ 🤖 RAG: Based on the Data Retention     │ │
│  └─ Incident Review  │  │ Policy v3 [Doc: retention-policy, p3]…  │ │
│                      │  │                                          │ │
│  📁 Last Week        │  │ Financial records must be retained       │ │
│  ├─ Q4 Revenue       │  │ for 7 years per SEC regulations.        │ │
│  ├─ PTO Policy       │  │ Tax documents: 10 years.                │ │
│  └─ Deploy Guide     │  │                                          │ │
│                      │  │ 📎 Sources                               │ │
│                      │  │ ┌──────────────────────────────────┐    │ │
│                      │  │ │ 📄 Data Retention Policy v3       │    │ │
│                      │  │ │    Section 3.1 — Financial Records│    │ │
│                      │  │ │    Relevance: 94%  ·  Page 3      │    │ │
│                      │  │ ├──────────────────────────────────┤    │ │
│                      │  │ │ 📄 Revenue Recognition Policy     │    │ │
│                      │  │ │    Section 2.3 — Tax Documents    │    │ │
│                      │  │ │    Relevance: 87%  ·  Page 5      │    │ │
│                      │  │ └──────────────────────────────────┘    │ │
│                      │  └─────────────────────────────────────────┘ │
│                      │                                               │
│                      │  ┌─────────────────────────────────────────┐ │
│                      │  │ 👤 You: And what about email retention?  │ │
│                      │  └─────────────────────────────────────────┘ │
│                      │                                               │
│                      │  ┌─────────────────────────────────────────┐ │
│                      │  │ 🤖 RAG: According to the same policy    │ │
│                      │  │ [Doc: retention-policy, p4], email      │ │
│                      │  │ communications must be retained for     │ │
│                      │  │ 3 years. This includes...              │ │
│                      │  │                                          │ │
│                      │  │ 📎 Sources                               │ │
│                      │  │ ┌──────────────────────────────────┐    │ │
│                      │  │ │ 📄 Data Retention Policy v3       │    │ │
│                      │  │ │    Section 3.5 — Email             │    │ │
│                      │  │ │    Relevance: 92%  ·  Page 4      │    │ │
│                      │  │ └──────────────────────────────────┘    │ │
│                      │  └─────────────────────────────────────────┘ │
│                      │                                               │
│                      │  ┌─────────────────────────────────────────┐ │
│                      │  │ Type your message...              [⏎] │ │
│                      │  └─────────────────────────────────────────┘ │
└──────────────────────┴──────────────────────────────────────────────┘
```

### States

```
LOADING (first token not yet arrived):
  🤖 ▌ (blinking cursor)

STREAMING:
  🤖 Based on the Data Retention Policy v3 [Doc: retention-policy, p3],
     financial records must be retained▌

COMPLETE:
  🤖 Based on the Data Retention Policy v3 [Doc: retention-policy, p3],
     financial records must be retained for 7 years per SEC regulations.
     Tax documents: 10 years.
     ─────────────────────────────────────────
     📎 2 sources

ERROR:
  🤖 ⚠️ Unable to generate response. The language model is temporarily
     unavailable. Please try again. [Retry]
```

---

## Conversation Data Model

### Backend Schema

```sql
-- Conversations
CREATE TABLE conversations (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL,
    user_id         UUID NOT NULL,
    title           VARCHAR(256),           -- Auto-generated from first message
    pipeline_id     UUID,                   -- Which pipeline to use
    status          VARCHAR(16) DEFAULT 'active',  -- 'active' | 'archived'
    message_count   INTEGER DEFAULT 0,
    total_tokens    BIGINT DEFAULT 0,       -- Total tokens used in this conversation
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now()
);

-- Messages
CREATE TABLE messages (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            VARCHAR(16) NOT NULL,   -- 'user' | 'assistant' | 'system'
    content         TEXT NOT NULL,
    citations       JSONB DEFAULT '[]',     -- [{chunk_id, doc_id, title, snippet, score, page}]
    token_count     INTEGER,
    guard_result    JSONB DEFAULT '{}',     -- Guard output for this message
    feedback        VARCHAR(16),            -- 'thumbs_up' | 'thumbs_down' | null
    feedback_comment TEXT,
    metadata        JSONB DEFAULT '{}',     -- {latency_ms, model, cache_hit, ...}
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_msg_conv ON messages(conversation_id, created_at);
```

### API Endpoints

```
POST   /api/v1/conversations                    Create new conversation
GET    /api/v1/conversations                    List user's conversations (paginated)
GET    /api/v1/conversations/{id}               Get conversation with messages
DELETE /api/v1/conversations/{id}               Delete conversation
PATCH  /api/v1/conversations/{id}               Rename conversation

POST   /api/v1/conversations/{id}/messages      Send a message (triggers RAG pipeline)
POST   /api/v1/conversations/{id}/messages/stream  Send + stream response (SSE)
PUT    /api/v1/conversations/{id}/messages/{mid}/feedback  Rate a response
```

### Send Message Request

```json
{
  "content": "And what about email retention?",
  "pipeline_id": "optional-override"
}
```

### Send Message Response

```json
{
  "message_id": "msg-uuid",
  "role": "assistant",
  "content": "According to the same policy [Doc: ...], email communications must be retained for 3 years.",
  "citations": [
    {
      "chunk_id": "chu-001",
      "doc_id": "doc-retention-v3",
      "title": "Data Retention Policy v3",
      "snippet": "3.5 Email Communications: 3 years.",
      "score": 0.92,
      "page_number": 4,
      "source_type": "nextcloud",
      "source_ref": "Engineering/policies/retention-policy-v3.pdf",
      "nextcloud_file_id": "12345",
      "url": "http://localhost:6032/apps/files/files/12345?dir=/Engineering/policies&openfile=true"
    }
  ],
  "metadata": {
    "model": "deepseek-r1:8b",
    "latency_ms": 1850,
    "cache_hit": false,
    "guard": {"input_blocked": false, "output_flags": []}
  }
}
```

---

## Context Window Management

### Problem

A conversation with 20 turns could have 20,000+ tokens of history. The LLM
context window is 8,192 tokens. We need to decide what goes in.

### Strategy: Sliding Window + Compaction

```
┌─────────────────────────────────────────────────────────────┐
│                    LLM CONTEXT WINDOW (8K tokens)            │
│                                                              │
│  ┌──────────────────┐  ← SYSTEM PROMPT (fixed, ~500 tokens) │
│  │ System prompt     │                                       │
│  └──────────────────┘                                        │
│                                                              │
│  ┌──────────────────┐  ← COMPACTED HISTORY (~1K tokens)     │
│  │ [Earlier: User    │    Summarized by small model when     │
│  │  asked about      │    conversation exceeds budget        │
│  │  retention policy.│                                       │
│  │  Assistant cited  │                                       │
│  │  sections 3.1-3.5]│                                       │
│  └──────────────────┘                                        │
│                                                              │
│  ┌──────────────────┐  ← RECENT MESSAGES (up to ~4K tokens) │
│  │ User: What about  │    Last N complete turns, kept in     │
│  │   email retention?│    full. N depends on token budget.   │
│  │ Assistant: Accor- │                                       │
│  │   ding to policy  │                                       │
│  │   [Doc: ...]...   │                                       │
│  └──────────────────┘                                        │
│                                                              │
│  ┌──────────────────┐  ← RETRIEVED CHUNKS (~2.5K tokens)    │
│  │ [Source 1] Data   │    Current query's top-5 chunks       │
│  │ Retention Policy  │                                       │
│  │ Section 3.5: ...  │                                       │
│  │ [Source 2] ...    │                                       │
│  └──────────────────┘                                        │
│                                                              │
│  Current query: "And what about email retention?"            │
└─────────────────────────────────────────────────────────────┘

Token budget:
  System prompt:    ~500
  Compacted history: ~1,000  (summarized, grows slowly)
  Recent messages:  ~4,000   (last N full turns)
  Retrieved chunks: ~2,500   (top-5 chunks, ~500 tokens each)
  Current query:    ~100
  ─────────────────────────
  Total:            ~8,100   ← Fits in 8K window
```

### Compaction Algorithm

```
WHEN: total_history_tokens > COMPACTION_THRESHOLD (default: 5000)
       OR message_count > MAX_UNCOMPACTED_MESSAGES (default: 12)

ACTION:
  1. Take all messages older than the last N (default N=6)
  2. Call a small/cheap model (ollama-chat, 1.5B):
       "Summarize this conversation. Focus on:
        - Key facts and decisions mentioned
        - Documents and sections cited
        - Any numbers, dates, or policies referenced
        Keep the summary under 300 words."
  3. Replace old messages with a single system message:
       role: "system"
       content: "[Earlier in this conversation: {summary}]"
  4. Keep last N messages in full (most relevant for follow-ups)

TRIGGER: Re-compact when new messages push total over threshold.
         (Typically every ~10 turns after first compaction)
```

### What Gets Compressed vs Kept

```
Messages:  [1][2][3][4][5][6][7][8][9][10][11][12][13][14][15]
                                                ↑
                                        compaction boundary

  [1]–[9]  → Compressed into summary: "[Earlier: User asked about retention
              policy. Assistant cited Data Retention Policy v3 sections
              3.1 (7yr financial), 3.3 (7yr employee), 3.5 (3yr email).
              User also asked about GDPR. Assistant cited GDPR Compliance
              Framework sections about data subject rights.]"

  [10]–[15] → Kept in full (recent context)
```

---

## Citation Format

### In the LLM Response

The LLM generates text with `[Source N]` markers:

```
Based on the Data Retention Policy v3 [Source 1], financial records
must be retained for 7 years. Email communications have a shorter
retention period of 3 years [Source 1]. For tax documents, the
retention period is 10 years [Source 2].
```

### Post-Processing → Clickable Citations

The frontend parses `[Source N]` markers and renders them as clickable
superscript badges:

```
Based on the Data Retention Policy v3¹, financial records must be
retained for 7 years. Email communications have a shorter retention
period of 3 years¹. For tax documents, the retention period is
10 years².

¹ Data Retention Policy v3 — Section 3.1, 3.5
² Revenue Recognition Policy — Section 2.3
```

Hovering the badge shows the full snippet. Clicking scrolls to the
source card at the bottom.

### Source Cards (below each response)

```
📎 2 Sources

┌──────────────────────────────────────────────────────────┐
│ 📄 Data Retention Policy v3                    ▸ Expand  │
│    Section 3.1 — Financial Records                       │
│    "3.1 Financial Records: 7 years per SEC regulations.  │
│     This applies to all financial transactions, audit    │
│     trails, and supporting documentation.                │
│     Retention period starts at fiscal year-end."         │
│    Relevance: 94%  ·  Page 3  ·  Version 3 (active)     │
├──────────────────────────────────────────────────────────┤
│ 📄 Revenue Recognition Policy                 ▸ Expand  │
│    Section 2.3 — Tax Documents                           │
│    "2.3 Tax Documents: 10 years. Includes all filings,   │
│     supporting schedules, correspondence with tax        │
│     authorities, and transfer pricing documentation."    │
│    Relevance: 87%  ·  Page 5  ·  Version 2 (active)     │
└──────────────────────────────────────────────────────────┘
```

### Clickable Source Links

Each source card title is a hyperlink that opens the original document in its
source system. The backend enriches every citation with `source_type`,
`source_ref`, and source-specific identifiers; the frontend builds the URL.

| Source type | Fields used | URL construction |
|-------------|-------------|------------------|
| `nextcloud` | `nextcloud_file_id`, `source_ref` | `http://localhost:6032/apps/files/files/{fileid}?dir={parent_dir}&openfile=true`. If `nextcloud_file_id` is missing, fall back to folder scroll-to: `/apps/files/?dir={dir}&scrollto={filename}`. |
| `outline` | `url` (from crawl metadata), `source_ref` | Prefer the stored `url` (e.g. `http://localhost:6030/doc/{documentId}`); fall back to `/doc/{source_ref}`. |

Example Nextcloud citation payload returned by the query API:

```json
{
  "chunk_id": "chu-001",
  "doc_id": "doc-retention-v3",
  "title": "Data Retention Policy v3",
  "snippet": "3.5 Email Communications: 3 years.",
  "score": 0.92,
  "source_type": "nextcloud",
  "source_ref": "Engineering/policies/retention-policy-v3.pdf",
  "nextcloud_file_id": "12345",
  "url": "http://localhost:6032/apps/files/files/12345?dir=/Engineering/policies&openfile=true"
}
```

---

## Frontend Tech Stack

### Stack

| Layer | Choice | Why |
|-------|--------|-----|
| Framework | React 18 + Vite | Fast dev, small bundle, modern |
| Styling | Tailwind CSS | Clean, consistent, dark mode built-in |
| Markdown | react-markdown + remark-gfm | Tables, code blocks, lists |
| Syntax highlighting | react-syntax-highlighter | Code blocks in responses |
| Streaming | EventSource (SSE) | Native browser API, no library needed |
| Icons | Lucide React | Clean, lightweight |
| State | React Context + useReducer | Simple, no Redux overhead |
| Build | Static HTML + JS (Vite build) | Served by nginx:alpine (~10MB image) |

### Why not Next.js

Next.js is 200MB+ node_modules, needs server-side rendering. For a demo,
a static React SPA served by nginx:alpine is 10MB. Faster build, simpler
deploy, fits in 8GB without taking resources from the RAG pipeline.

### Docker

```yaml
chat-ui:
  build: ../services/chat-ui
  container_name: rag-chat-ui
  ports:
    - "3001:80"
  labels:
    - "traefik.http.routers.chat.rule=PathPrefix(`/`)"
  deploy:
    resources:
      limits:
        memory: 50M
```

---

## Conversation Lifecycle in the UI

```
1. User opens http://localhost:3001
   → Sees empty state: "Ask anything about your documents"
   → Sidebar shows previous conversations (if any)

2. User types: "What's the data retention policy?"
   → POST /api/v1/conversations (auto-create on first message)
   → POST /api/v1/conversations/{id}/messages/stream
   → SSE events: token stream + source events
   → UI renders streaming text with blinking cursor

3. Response complete
   → Citations parsed from [Source N] markers
   → Source cards rendered below response
   → Conversation title auto-generated: "Data Retention Policy"

4. User types follow-up: "And what about email?"
   → Same conversation context sent to backend
   → Backend includes previous turn(s) in LLM context
   → Response references "the same policy" — context works

5. Conversation gets long (20+ turns)
   → Backend compacts old turns into summary
   → User doesn't notice — recent turns still in full

6. User starts new conversation
   → Click "+ New Chat" in sidebar
   → Clean slate, no context from previous conversation

7. User gives feedback
   → Click 👍 or 👎 on a response
   → PUT /api/v1/conversations/{id}/messages/{mid}/feedback
   → Logged to query_log for eval
```

---

## Multi-Turn: What Changes in the Backend

### Conversation-Aware Pipeline

```
Current (single-turn):
  Query → retrieve → generate → return

New (multi-turn):
  Query + conversation_history → context_builder → retrieve → generate → return
```

### Context Builder

```python
def build_conversation_context(
    current_query: str,
    messages: list[Message],
    max_tokens: int = 8000,
) -> tuple[str, str]:
    """
    Build the LLM context from conversation history.

    Returns:
      - system_prompt_with_history (str): system prompt + compacted history
      - user_prompt_with_context (str): current query + relevant recent turns
    """
    system_tokens = 500   # fixed prompt
    chunk_tokens = 2500   # reserved for retrieved chunks
    available = max_tokens - system_tokens - chunk_tokens  # ~5000

    # Split: recent N turns in full, older turns compacted
    recent_turns = []
    history_tokens = 0
    compaction_boundary = 0

    for msg in reversed(messages):
        msg_tokens = estimate_tokens(msg.content)
        if history_tokens + msg_tokens < available * 0.7:  # 70% for recent
            recent_turns.insert(0, msg)
            history_tokens += msg_tokens
            compaction_boundary += 1
        else:
            break

    # Compact older messages
    older = messages[:-compaction_boundary] if compaction_boundary < len(messages) else []
    if older:
        summary = compact_messages(older)  # call cheap model
        system_extra = f"\n\n[Earlier in this conversation: {summary}]"
    else:
        system_extra = ""

    # Build recent context string
    recent_str = ""
    for msg in recent_turns:
        role = "User" if msg.role == "user" else "Assistant"
        recent_str += f"{role}: {msg.content}\n\n"

    return system_extra, recent_str + f"User: {current_query}"
```

### How Retriever Uses Conversation Context

The retriever can optionally use recent conversation turns to improve search:

```
Current query: "And what about email?"
Without context: → searches for "email" (too broad, might match "email server runbook")
With context:     → previous turn was about "data retention policy"
                  → searches: "email retention policy" (automatically enriched)
```

This is **implicit** context enrichment — the query rewriter prepends key terms
from the last 2 turns. No extra LLM call needed. The auto-weight classifier
already handles query expansion naturally.

---

## Demo Narrative with Chat UI

```
10:00  Alice opens chat.acmecorp.com (http://localhost:3001)
       Clean dark UI. Sidebar shows her Engineering conversations.

10:01  Alice: "What's our data retention policy for financial records?"

       Streaming response starts in <500ms:
         "Based on the Data Retention Policy v3..."
         Sources appear below with expandable cards.

10:02  Alice: "And emails?"
       (System understands context: "emails" refers to retention)

       Response: "Email communications must be retained for 3 years [Source 1]."
       Cites the SAME document, Section 3.5 — follow-up works.

10:05  Alice: "Compare this with GDPR requirements"
       (Cross-document question)

       System retrieves from GDPR Compliance Framework AND Retention Policy.
       Agentic decomposition fires (2 sub-queries).
       Response compares both, with citations from both docs.

10:10  Alice gives thumbs up. Feedback logged.

10:15  Alice starts a new chat: "New Conversation"
       Clean slate. Asks about incident postmortems. No retention context leaks.
```

---

## What the Demo Shows vs Curl

| Capability | curl demo | Chat UI demo |
|-----------|-----------|-------------|
| Basic Q&A | ✅ | ✅ |
| Streaming tokens | ✅ (raw SSE) | ✅ (animated text) |
| Source citations | ✅ (JSON) | ✅ (hoverable badges + cards) |
| Multi-turn follow-up | ❌ | ✅ "And what about email?" |
| Context compaction | ❌ | ✅ Long conversations stay coherent |
| Conversation switching | ❌ | ✅ Sidebar, named conversations |
| Feedback | ✅ (API) | ✅ (👍👎 buttons) |
| Markdown rendering | ❌ | ✅ Tables, code, lists |
| Looks like a product | ❌ | ✅ |
| Convincing to stakeholders | ❌ | ✅ |

---

## Discussion Questions

1. **Chat UI as separate service or embedded in query-api?** Separate service (React SPA on nginx). Clean separation. Query API stays a pure JSON API.

2. **Auth in the UI**: Keycloak login flow? Or hardcoded user selector for demo? Keycloak login is more realistic but adds friction. For demo: dropdown to switch users (Alice, Bob, Carol, Dave, Eve) with their Keycloak tokens. Real auth is a config change.

3. **Conversation persistence**: Store in PostgreSQL (conversations + messages tables). For a demo, local storage is also fine. But PostgreSQL is more realistic.

4. **Citation format**: `[Source N]` markers in LLM response → parsed by frontend. Or should the backend return structured citations alongside the text? Backend returns BOTH: raw text with markers AND a citations array. Frontend can choose how to render.

5. **Dark mode only?** Copilot is dark. Enterprise tools are often light. Both? Tailwind dark mode makes this easy — toggle in settings.

6. **Code blocks in responses**: The LLM might generate code examples (from runbook docs). Syntax highlighting needed. react-syntax-highlighter handles this.
