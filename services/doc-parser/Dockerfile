FROM python:3.11-slim

WORKDIR /app

# pymupdf ships its own MuPDF binaries — zero system deps needed.
# Use Tsinghua mirror for faster downloads in China; falls back to official PyPI.
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
COPY requirements.txt .
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r requirements.txt

COPY app/ ./app/

EXPOSE 8000

CMD ["python", "-m", "app.main"]
