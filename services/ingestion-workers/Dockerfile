FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "aiokafka>=0.10" \
    "httpx>=0.27" \
    "asyncpg>=0.29" \
    "pydantic>=2.7" \
    "qdrant-client>=1.9" \
    "boto3>=1.34"

COPY app/ ./app/

CMD ["python", "-m", "app.normalizer_worker"]
