"""
Gmail Service for AnupPilot.
Handles per-user Google OAuth 2.0 tokens, email syncing, and sending emails with PDF resume attachments.
"""

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
import os
import sys

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ai_classifier import classify_email_content
import json
from models import Application, SyncedEmail, User, db

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import Flow
    from googleapiclient.discovery import build
    GOOGLE_LIBS_AVAILABLE = True
except ImportError:
    Request = None
    Credentials = None
    Flow = None
    build = None
    GOOGLE_LIBS_AVAILABLE = False

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]


def _get_token_dir() -> str:
    token_dir = current_app.config.get("TOKEN_FOLDER") or os.path.join(current_app.root_path, "tokens")
    os.makedirs(token_dir, exist_ok=True)
    return token_dir


def get_user_token_path(user_id: int) -> str:
    return os.path.join(_get_token_dir(), f"user_{int(user_id)}_token.json")


def get_credentials_file() -> str | None:
    """Look for credentials.json in project root or instance/ folder."""
    candidates = [
        os.path.join(current_app.root_path, "credentials.json"),
        os.path.join(current_app.root_path, "instance", "credentials.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def is_gmail_configured() -> bool:
    """True when credentials.json OR GOOGLE_CLIENT_ID + GOOGLE_CLIENT_SECRET are present."""
    if get_credentials_file():
        return True
    return bool(
        current_app.config.get("GOOGLE_CLIENT_ID")
        and current_app.config.get("GOOGLE_CLIENT_SECRET")
    )


def _build_flow(state: str | None = None):
    if not GOOGLE_LIBS_AVAILABLE:
        raise RuntimeError(
            "Google API packages are missing. Run: py -3.11 -m pip install -r requirements.txt"
        )

    redirect_uri = current_app.config.get(
        "GOOGLE_REDIRECT_URI", "http://127.0.0.1:5001/auth/google/callback"
    )
    creds_file = get_credentials_file()

    if creds_file:
        flow = Flow.from_client_secrets_file(creds_file, scopes=SCOPES, state=state)
    elif current_app.config.get("GOOGLE_CLIENT_ID") and current_app.config.get("GOOGLE_CLIENT_SECRET"):
        client_config = {
            "web": {
                "client_id": current_app.config["GOOGLE_CLIENT_ID"],
                "client_secret": current_app.config["GOOGLE_CLIENT_SECRET"],
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [redirect_uri],
            }
        }
        flow = Flow.from_client_config(client_config, scopes=SCOPES, state=state)
    else:
        raise FileNotFoundError(
            "Gmail OAuth is not configured yet. Add credentials.json (or set GOOGLE_CLIENT_ID & GOOGLE_CLIENT_SECRET in .env)."
        )

    flow.redirect_uri = redirect_uri
    return flow


def get_user_creds(user_id: int):
    if not GOOGLE_LIBS_AVAILABLE:
        return None
    try:
        user = db.session.get(User, int(user_id))
        if user and user.gmail_token_json:
            return Credentials.from_authorized_user_info(json.loads(user.gmail_token_json), SCOPES)
    except Exception:
        pass
    token_path = get_user_token_path(user_id)
    if not os.path.isfile(token_path):
        return None
    try:
        return Credentials.from_authorized_user_file(token_path, SCOPES)
    except Exception:
        return None


def save_user_creds(user_id: int, creds) -> None:
    raw_json = creds.to_json()
    try:
        user = db.session.get(User, int(user_id))
        if user:
            user.gmail_token_json = raw_json
            db.session.commit()
    except Exception:
        db.session.rollback()
    token_path = get_user_token_path(user_id)
    with open(token_path, "w", encoding="utf-8") as fh:
        fh.write(raw_json)


def refresh_user_creds(user_id: int):
    creds = get_user_creds(user_id)
    if not creds:
        return None
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_user_creds(user_id, creds)
        except Exception as exc:
            print(f"[ANUPPILOT GMAIL] Token refresh failed for user {user_id}: {exc}", file=sys.stdout, flush=True)
            return None
    return creds if creds.valid else None


def is_gmail_connected(user_id: int) -> bool:
    """Return True if the user has valid or refreshable Gmail OAuth credentials."""
    creds = get_user_creds(user_id)
    if not creds:
        return False
    return bool(creds.valid or (creds.expired and creds.refresh_token))


def disconnect_gmail(user_id: int) -> bool:
    removed = False
    try:
        user = db.session.get(User, int(user_id))
        if user and user.gmail_token_json:
            user.gmail_token_json = None
            db.session.commit()
            removed = True
    except Exception:
        db.session.rollback()
    token_path = get_user_token_path(user_id)
    if os.path.isfile(token_path):
        os.remove(token_path)
        removed = True
    return removed


def start_google_auth(user_id: int) -> tuple[bool, str, str | None]:
    """Generate Google OAuth authorization URL and CSRF state."""
    try:
        flow = _build_flow()
        auth_url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        return True, auth_url, state
    except Exception as exc:
        return False, str(exc), None


def complete_google_auth(user_id: int, authorization_response_url: str, expected_state: str | None = None) -> tuple[bool, str]:
    """Exchange OAuth callback URL for tokens and store them per user."""
    try:
        # Allow local http:// callback in development only
        if authorization_response_url.startswith(("http://127.0.0.1", "http://localhost")):
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

        flow = _build_flow(state=expected_state)
        flow.fetch_token(authorization_response=authorization_response_url)
        creds = flow.credentials
        save_user_creds(user_id, creds)
        return True, "Gmail connected successfully!"
    except Exception as exc:
        return False, f"Failed to connect Gmail: {exc}"


def fetch_recent_job_emails(user_id: int, max_results: int = 25) -> dict:
    """
    Fetch recent job/internship emails from Gmail, classify them, and persist without duplicates.
    """
    if not is_gmail_connected(user_id):
        return {
            "success": False,
            "error": "Gmail is not connected yet. Open Settings to connect Gmail first.",
            "emails": [],
            "synced_count": 0,
        }

    creds = refresh_user_creds(user_id)
    if not creds:
        return {
            "success": False,
            "error": "Your Gmail session expired. Please reconnect Gmail in Settings.",
            "emails": [],
            "synced_count": 0,
        }

    try:
        service = build("gmail", "v1", credentials=creds)
        query = (
            "(subject:internship OR subject:application OR subject:interview "
            "OR subject:shortlisted OR subject:offer OR subject:assessment "
            "OR subject:hiring OR subject:job OR subject:selection) newer_than:30d"
        )
        results = service.users().messages().list(
            userId="me",
            q=query,
            maxResults=max_results,
        ).execute()

        messages = results.get("messages", []) or []
        new_records = []

        for msg in messages:
            gmail_id = msg.get("id")
            if not gmail_id:
                continue

            msg_data = service.users().messages().get(
                userId="me",
                id=gmail_id,
                format="metadata",
                metadataHeaders=["Subject", "From", "To", "Message-ID"],
            ).execute()

            headers = msg_data.get("payload", {}).get("headers", []) or []
            subject = ""
            sender = ""
            recipient = ""
            message_id = gmail_id

            for h in headers:
                name = (h.get("name") or "").lower()
                val = h.get("value") or ""
                if name == "subject":
                    subject = val
                elif name == "from":
                    sender = val
                elif name == "to":
                    recipient = val
                elif name == "message-id" and val:
                    message_id = val.strip()

            existing = SyncedEmail.query.filter_by(user_id=user_id, message_id=message_id).first()
            if existing:
                continue

            snippet = (msg_data.get("snippet") or "")[:500]
            internal_ms = msg_data.get("internalDate")
            try:
                msg_date = datetime.fromtimestamp(int(internal_ms) / 1000.0, tz=timezone.utc).replace(tzinfo=None)
            except (TypeError, ValueError):
                msg_date = datetime.now(timezone.utc).replace(tzinfo=None)

            classification = classify_email_content(subject, snippet, user_id=user_id)

            record = SyncedEmail(
                user_id=user_id,
                message_id=message_id,
                thread_id=msg_data.get("threadId") or "",
                subject=subject[:500],
                sender=sender[:256],
                recipient=recipient[:256],
                date=msg_date,
                snippet=snippet,
                company_name=(classification.get("company_name") or "Unknown Company")[:200],
                role=(classification.get("role") or "Position")[:200],
                status=(classification.get("status") or "New")[:50],
            )
            db.session.add(record)
            try:
                db.session.commit()
                new_records.append(record)
            except IntegrityError:
                db.session.rollback()

        all_emails = (
            SyncedEmail.query.filter_by(user_id=user_id)
            .order_by(SyncedEmail.date.desc(), SyncedEmail.id.desc())
            .all()
        )
        return {
            "success": True,
            "synced_count": len(new_records),
            "emails": [e.to_dict() for e in all_emails],
        }
    except Exception as exc:
        print(f"[ANUPPILOT GMAIL] Sync error: {exc}", file=sys.stdout, flush=True)
        return {
            "success": False,
            "error": f"Gmail sync failed: {exc}",
            "emails": [],
            "synced_count": 0,
        }


def send_email_via_gmail(
    user_id: int,
    to_email: str,
    subject: str,
    body: str,
    html_body: str | None = None,
    attachment_path: str | None = None,
    attachment_filename: str | None = None,
    attachment_bytes: bytes | None = None,
) -> tuple[bool, str]:
    """Send an email via Gmail API with optional HTML alternative and PDF attachment."""
    if not is_gmail_connected(user_id):
        return False, "Gmail is not connected yet. Connect Gmail in Settings first."

    creds = refresh_user_creds(user_id)
    if not creds:
        return False, "Gmail token expired. Please reconnect Gmail in Settings."

    try:
        msg = EmailMessage()
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        if html_body:
            msg.add_alternative(html_body, subtype="html")

        pdf_bytes = attachment_bytes
        if pdf_bytes is None and attachment_path and os.path.isfile(attachment_path):
            with open(attachment_path, "rb") as fh:
                pdf_bytes = fh.read()
        if pdf_bytes:
            msg.add_attachment(
                pdf_bytes,
                maintype="application",
                subtype="pdf",
                filename=attachment_filename or "resume.pdf",
            )

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        service = build("gmail", "v1", credentials=creds)
        service.users().messages().send(userId="me", body={"raw": raw}).execute()
        return True, "Application email sent successfully via Gmail!"
    except Exception as exc:
        return False, f"Failed to send email: {exc}"


def mark_email_as_applied(user_id: int, synced_email: SyncedEmail) -> tuple[Application, bool]:
    """Create a tracked Application from a SyncedEmail if not already tracked."""
    existing = Application.query.filter_by(
        user_id=user_id, gmail_message_id=synced_email.message_id
    ).first()
    if existing:
        return existing, False

    mapped_status = (
        synced_email.status
        if synced_email.status in {"Applied", "Shortlisted", "Interview", "Offer", "Rejected"}
        else "Applied"
    )
    app_record = Application(
        user_id=user_id,
        title=synced_email.role or "Position",
        company=synced_email.company_name or "Unknown Company",
        location="",
        job_type="Internship" if "intern" in (synced_email.role or "").lower() else "Full-time",
        status=mapped_status,
        gmail_message_id=synced_email.message_id,
        company_email=synced_email.sender or "",
        source="gmail_sync",
    )
    db.session.add(app_record)
    db.session.commit()
    return app_record, True
