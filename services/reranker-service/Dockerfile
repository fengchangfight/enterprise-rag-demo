FROM python:3.11-slim

WORKDIR /app

# Install CPU-only PyTorch first to avoid pulling CUDA wheels.
# A pre-downloaded wheel can be placed in ./wheels/ to avoid slow downloads
# from pytorch.org in restricted networks. If absent, pip falls back to the
# remote index.
COPY wheels/ /tmp/wheels/
RUN if ls /tmp/wheels/torch-*+cpu-*.whl 1>/dev/null 2>&1; then \
        # Install the local torch wheel but resolve dependencies via the mirror.
        pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
            /tmp/wheels/torch-*+cpu-*.whl; \
    else \
        pip install --no-cache-dir \
            "torch==2.3.1+cpu" \
            --extra-index-url https://download.pytorch.org/whl/cpu; \
    fi

# Install remaining Python dependencies.
# Pin transformers<5 to avoid incompatibilities between torch 2.3.1 and
# the 5.x transformers line (which can raise NameError on import).
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "fastapi>=0.111" \
    "uvicorn[standard]>=0.30" \
    "pydantic>=2.7" \
    "httpx>=0.27" \
    "transformers<5.0,>=4.41" \
    "sentence-transformers>=3.0,<4.0"

# Persistent model cache (bind-mount or named volume at runtime)
RUN mkdir -p /app/models
ENV SENTENCE_TRANSFORMERS_HOME=/app/models
ENV HF_HOME=/app/models

COPY app/ ./app/

EXPOSE 8500

HEALTHCHECK --interval=10s --timeout=5s --retries=5 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://localhost:8500/health'); assert r.status == 200"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8500", "--workers", "1"]
