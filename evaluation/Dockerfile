FROM python:3.11-slim

WORKDIR /app

COPY pyproject.toml .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "ragas>=0.1" \
    "datasets>=2.19" \
    "pandas>=2.2" \
    "httpx>=0.27" \
    "pydantic>=2.7"

COPY app/ ./app/
COPY app/datasets/ ./datasets/

RUN mkdir -p /app/results

ENTRYPOINT ["python", "-m", "app.eval_runner"]
