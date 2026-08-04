FROM python:3.11-slim

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Base deps (always needed)
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "fastapi>=0.111" \
    "uvicorn[standard]>=0.30" \
    "pydantic>=2.7" \
    "httpx>=0.27"

# Optional: local embedding models (MiniLM, BGE, etc.)
# Set INSTALL_LOCAL_EMBEDDING=true to include sentence-transformers (~2 GB with torch).
# Without this, only API-based providers (ZhipuAI, OpenAI) are available.
ARG INSTALL_LOCAL_EMBEDDING=false
RUN if [ "$INSTALL_LOCAL_EMBEDDING" = "true" ]; then \
      pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
        "sentence-transformers>=3.0"; \
    fi

COPY app/ ./app/

EXPOSE 8400

HEALTHCHECK --interval=10s --timeout=5s --retries=5 \
    CMD curl -f http://localhost:8400/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8400", "--workers", "2"]
