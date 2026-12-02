"""One-time Gmail OAuth setup.

Run this once after creating an OAuth Desktop client in Google Cloud Console
and downloading credentials.json. It opens a browser, you click Allow, and the
resulting token is saved to GMAIL_TOKEN_PATH.

If the credentials file is missing, prints exact step-by-step instructions for
creating one — there is no way to do these steps without a browser.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

CRED = Path(os.environ.get("GMAIL_CREDENTIALS_PATH", "./secrets/credentials.json"))
TOKEN = Path(os.environ.get("GMAIL_TOKEN_PATH", "./secrets/token.json"))
ACCOUNT = os.environ.get("GMAIL_ACCOUNT", "sonavane.arnav2@gmail.com")

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]


SETUP_HELP = f"""
GMAIL OAUTH SETUP — credentials.json not found at {CRED.resolve()}

This part requires a browser. Follow these steps once:

  1. Go to https://console.cloud.google.com/apis/dashboard
     Sign in as {ACCOUNT} (or whatever account will own the agent).

  2. Create or pick a project (top dropdown). Note: gcloud already has project
     'learned-fusion-493607-s4' under arnav@metronis.space — you can use that
     one if you log into the same account.

  3. Enable Gmail API:
       APIs & Services → Library → search "Gmail API" → click → Enable.

  4. Configure OAuth consent screen:
       APIs & Services → OAuth consent screen → External → Create.
       App name: "Bharati Fire Mail Agent"
       User support email: <your email>
       Developer contact: <your email>
       Save → continue. On Scopes step, leave blank → continue. On Test users,
       click +Add Users and add: {ACCOUNT}. Save.

  5. Create the OAuth client:
       APIs & Services → Credentials → Create Credentials → OAuth client ID.
       Application type: Desktop app
       Name: "Bharati Fire Mail Agent — local"
       Create → Download JSON.

  6. Save the downloaded file as:
       {CRED.resolve()}

  7. Re-run this script:
       .venv/bin/python scripts/gmail_auth.py

  A browser window will open. Sign in as {ACCOUNT}. You will see a warning
  ("Google hasn't verified this app") — click Advanced → Go to {{app_name}}
  (unsafe) → Allow. The token is saved to {TOKEN.resolve()} and the agent
  can talk to Gmail from then on.
"""


def main() -> None:
    if not CRED.exists():
        print(SETUP_HELP)
        sys.exit(1)

    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request

    creds: Credentials | None = None
    if TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)

    if creds and creds.valid:
        print(f"Token at {TOKEN} is already valid for {ACCOUNT}.")
        return

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN.parent.mkdir(parents=True, exist_ok=True)
            TOKEN.write_text(creds.to_json())
            print(f"Refreshed token saved to {TOKEN}.")
            return
        except Exception as exc:
            print(f"Refresh failed ({exc}); falling back to full OAuth flow.")

    flow = InstalledAppFlow.from_client_secrets_file(str(CRED), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    TOKEN.write_text(creds.to_json())
    print(f"\nSuccess. Token saved to {TOKEN}.")
    print(f"You can now run the inbox watcher.")


if __name__ == "__main__":
    main()
