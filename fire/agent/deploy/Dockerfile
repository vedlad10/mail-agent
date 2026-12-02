FROM python:3.13-slim

# Bharati Fire mail agent — runs the watcher loop in a container.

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

# App code (catalog + corpus must be baked in or mounted at /app/data).
COPY src ./src
COPY scripts ./scripts

# Catalog + domain rules are read-only data — bake them in.
COPY data/catalog.json ./data/catalog.json
COPY data/domain_rules.json ./data/domain_rules.json
# Corpus is bigger and changes rarely; mount in production.

# Secrets (Gmail token, .env) are mounted at runtime, never baked.
ENV DATA_DIR=/app/data \
    GMAIL_CREDENTIALS_PATH=/run/secrets/gmail_credentials.json \
    GMAIL_TOKEN_PATH=/app/data/gmail_token.json

CMD ["python", "scripts/watch_inbox.py", "--interval", "60"]
