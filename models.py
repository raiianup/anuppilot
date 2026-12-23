"""
Database models for AnupPilot.
"""

from datetime import datetime, timedelta, timezone
import hmac
import secrets
from flask import current_app
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app import db


def utcnow() -> datetime:
    """Return naive UTC datetime compatible with both SQLite and PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


VALID_STATUSES = ["Applied", "Shortlisted", "Interview", "Offer", "Rejected"]


class User(db.Model, UserMixin):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(120), default="")
    password_hash = db.Column(db.String(256), nullable=False)
    is_verified = db.Column(db.Boolean, default=False, nullable=False)
    verification_otp = db.Column(db.String(6))
    verification_otp_expires = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow)

    # Resume storage (isolated per user)
    resume_filename = db.Column(db.String(256))
    resume_path = db.Column(db.String(512))
    resume_data = db.Column(db.LargeBinary)
    gmail_token_json = db.Column(db.Text)

    # Default cold-email personalization
    default_template = db.Column(db.Text, default="")
    default_signature = db.Column(db.Text, default="")

    # Relationships
    applications = db.relationship(
        "Application", backref="user", lazy=True, cascade="all, delete-orphan"
    )
    synced_emails = db.relationship(
        "SyncedEmail", backref="user", lazy=True, cascade="all, delete-orphan"
    )

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        if not self.password_hash or not password:
            return False
        return check_password_hash(self.password_hash, password)

    def is_smtp_configured(self) -> bool:
        cfg = current_app.config
        return bool(cfg.get("SMTP_HOST") and cfg.get("SMTP_USER") and cfg.get("SMTP_PASS"))

    def generate_and_send_otp(self) -> tuple[bool, str, str]:
        """
        Generate a fresh 6-digit OTP, commit it to DB immediately,
        and send via SMTP if configured or print to terminal in dev mode.

        Returns:
            (success, mode, detail)
            - mode == 'smtp': detail is user-facing success message
            - mode == 'dev': detail is the generated OTP string
            - mode == 'smtp_error': detail is error message (OTP is also printed in dev)
        """
        import os as _os
        if (_os.getenv("SKIP_EMAIL_OTP") or "").strip().lower() in ("1", "true", "yes", "on"):
            for _attr in ("is_verified", "email_verified", "verified", "is_email_verified", "otp_verified"):
                if hasattr(self, _attr):
                    try:
                        setattr(self, _attr, True)
                    except Exception:
                        pass
            for _attr in ("otp_code", "otp_hash", "otp_expires_at", "otp_expiry"):
                if hasattr(self, _attr):
                    try:
                        setattr(self, _attr, None)
                    except Exception:
                        pass
            if "db" in globals():
                try:
                    db.session.commit()
                except Exception:
                    pass
            return True, "skip", "Email verification skipped"
        from otp_service import send_otp_email, send_otp_via_terminal

        expiry_minutes = int(current_app.config.get("OTP_EXPIRY_MINUTES", 10) or 10)
        otp = f"{secrets.randbelow(900000) + 100000:06d}"

        self.verification_otp = otp
        self.verification_otp_expires = utcnow() + timedelta(minutes=expiry_minutes)
        db.session.commit()

        if self.is_smtp_configured():
            cfg = current_app.config
            ok, msg = send_otp_email(
                to_email=self.email,
                otp=otp,
                smtp_host=cfg["SMTP_HOST"],
                smtp_port=cfg["SMTP_PORT"],
                smtp_user=cfg["SMTP_USER"],
                smtp_pass=cfg["SMTP_PASS"],
                smtp_from=cfg.get("SMTP_FROM") or cfg["SMTP_USER"],
            )
            if ok:
                return True, "smtp", msg
            return False, "smtp_error", msg

        send_otp_via_terminal(otp, self.email)
        return True, "dev", otp

    def verify_otp(self, submitted_otp: str) -> tuple[bool, str]:
        """
        Validate submitted OTP against saved DB record using consistent UTC timestamps.

        Returns:
            (is_valid, reason) where reason is 'ok', 'missing', 'wrong', or 'expired'.
        """
        entered = (submitted_otp or "").strip()
        if not entered:
            return False, "missing"

        saved = (self.verification_otp or "").strip()
        expires = self.verification_otp_expires

        if not saved or not expires:
            return False, "expired"

        if utcnow() > expires:
            return False, "expired"

        if not hmac.compare_digest(saved.encode("utf-8"), entered.encode("utf-8")):
            return False, "wrong"

        self.is_verified = True
        self.verification_otp = None
        self.verification_otp_expires = None
        db.session.commit()
        return True, "ok"


class Application(db.Model):
    """Track user's job and internship applications."""
    __tablename__ = "applications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Job details
    title = db.Column(db.String(200), nullable=False)
    company = db.Column(db.String(200), nullable=False)
    location = db.Column(db.String(200), default="")
    job_type = db.Column(db.String(50), default="Full-time")
    status = db.Column(db.String(50), default="Applied", nullable=False)
    applied_date = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    # Email / portal metadata
    gmail_message_id = db.Column(db.String(256))
    company_email = db.Column(db.String(200), default="")
    custom_url = db.Column(db.Text, default="")
    notes = db.Column(db.Text, default="")
    resume_filename = db.Column(db.String(256), default="")
    source = db.Column(db.String(50), default="manual")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title or "",
            "company": self.company or "",
            "location": self.location or "",
            "job_type": self.job_type or "Full-time",
            "status": self.status or "Applied",
            "applied_date": self.applied_date.isoformat() if self.applied_date else None,
            "applied_display": self.applied_date.strftime("%b %d, %Y") if self.applied_date else "N/A",
            "gmail_message_id": self.gmail_message_id or "",
            "company_email": self.company_email or "",
            "custom_url": self.custom_url or "",
            "notes": self.notes or "",
            "resume_filename": self.resume_filename or "",
            "source": self.source or "manual",
        }


class SyncedEmail(db.Model):
    """Gmail messages synced and classified per user."""
    __tablename__ = "synced_emails"
    __table_args__ = (
        db.UniqueConstraint("user_id", "message_id", name="uq_user_message"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Gmail metadata
    message_id = db.Column(db.String(256), nullable=False)
    thread_id = db.Column(db.String(256), default="")
    subject = db.Column(db.String(500), default="")
    sender = db.Column(db.String(256), default="")
    recipient = db.Column(db.String(256), default="")
    date = db.Column(db.DateTime)

    # Classification results
    company_name = db.Column(db.String(200), default="")
    role = db.Column(db.String(200), default="")
    status = db.Column(db.String(50), default="New")
    snippet = db.Column(db.Text, default="")
    synced_at = db.Column(db.DateTime, default=utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "message_id": self.message_id,
            "thread_id": self.thread_id or "",
            "subject": self.subject or "(No subject)",
            "sender": self.sender or "",
            "date": self.date.isoformat() if self.date else None,
            "date_display": self.date.strftime("%b %d, %Y") if self.date else "N/A",
            "company_name": self.company_name or "Unknown Company",
            "role": self.role or "Position",
            "status": self.status or "New",
            "snippet": self.snippet or "",
        }
