# Bharati Fire Mail Agent & Sales Desk

Draft-only AI email triage, GST-compliant quotation PDF generator, and 8-module proactive Sales Desk for **Bharati Fire Engineers (FIRE FITE)**.

> **Safety invariant:** Neither the watcher, the control panel, the WhatsApp approval flow, nor the sales desk ever sends external email automatically. Every automated action creates a Gmail draft (or local reply-option batch) for human review.

## Quickstart — Docker Compose (Recommended)

1. Copy `.env.example` to `.env` and fill in `ANTHROPIC_API_KEY` (and optional WhatsApp settings):
   ```bash
   cp .env.example .env
   ```
2. Place your Gmail OAuth client file at `secrets/credentials.json` and run `python scripts/gmail_auth.py` once to create `secrets/token.json`. Place your `catalog.json` / `domain_rules.json` / corpus files in `data/`.
3. Start the Control Panel (`http://127.0.0.1:8765`):
   ```bash
   docker compose up -d --build
   ```
4. Optionally start the containerized shadow-mode watcher:
   ```bash
   docker compose --profile watcher up -d
   ```

## Quickstart — Local Python (`.venv`)

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS:        source .venv/bin/activate
pip install -r requirements.txt
python scripts/control_panel.py
```

## Offline Verification

```bash
python scripts/sales_desk_checks.py
python scripts/regression_checks.py
```

## AWS EC2 Production Deployment

See [deploy/setup.txt](deploy/setup.txt), [deploy/runbook.txt](deploy/runbook.txt), [deploy/setup-ec2.sh](deploy/setup-ec2.sh), and [docs/sales_desk.md](docs/sales_desk.md).
