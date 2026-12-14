FROM python:3.12-slim
WORKDIR /app
ENV PME_PROJECT_ROOT=/app PLAYWRIGHT_BROWSERS_PATH=/app/work/download_browser \
    PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .env.example ./
COPY src/ src/
COPY scripts/bootstrap.py scripts/bootstrap.py
COPY configs/downloads.template.json configs/v2.template.json configs/
RUN python -m pip install --no-cache-dir -e ".[downloads,cloudflare]" \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
CMD ["python", "-c", "from scripts.bootstrap import initialize, ROOT; initialize(ROOT); from precision_molecular_editing.downloads.web import serve; serve('configs/downloads.json', port=8765)"]
