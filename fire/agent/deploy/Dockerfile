FROM python:3.13-slim

# Bharati Fire mail agent — runs the watcher loop or control panel in a container.

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install only system libs reportlab/pdfplumber need.
RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# App code (data/ and secrets/ are mounted at runtime, never baked into the image).
COPY src ./src
COPY scripts ./scripts
COPY docs ./docs

RUN mkdir -p /app/data /app/secrets /run/secrets

ENV DATA_DIR=/app/data \
    GMAIL_CREDENTIALS_PATH=/app/secrets/credentials.json \
    GMAIL_TOKEN_PATH=/app/secrets/token.json

EXPOSE 8765

CMD ["python", "scripts/watch_inbox.py", "--interval", "60"]
