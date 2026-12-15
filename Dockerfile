FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=0 \
    MPLBACKEND=Agg \
    ECBENCH_HOST=0.0.0.0 \
    ECBENCH_PORT=8000 \
    ECBENCH_DATA_DIR=/data \
    NPC_FAST_RETRY=1

WORKDIR /app

# Install Python dependencies first for clean Docker layer caching
COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

# Copy only the runtime benchmark code and datasets
COPY agent/__init__.py agent/prompts.py ./agent/
COPY data/ ./data/
COPY evaluation/ ./evaluation/
COPY tools/ ./tools/
COPY mcp_server/ ./mcp_server/
COPY models_config.json ./

RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", os.getenv(\"ECBENCH_PORT\", \"8000\"))}/health', timeout=3)"

CMD ["python", "-m", "mcp_server"]
