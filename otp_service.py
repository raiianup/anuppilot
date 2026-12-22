import urllib.request
import urllib.error
import os
import json
"""
Email OTP Service for AnupPilot.
Handles SMTP delivery and console/dev-mode OTP output.
"""

from email.message import EmailMessage
import smtplib
import ssl
import sys



def _send_via_resend(to_email, otp, smtp_from=None):
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    if not api_key:
        return False, "RESEND_API_KEY not configured"

    sender = (os.getenv("RESEND_FROM") or smtp_from or "onboarding@resend.dev").strip()
    payload = {
        "from": sender,
        "to": [to_email],
        "subject": "Your AnupPilot Verification Code",
        "html": f"<p>Your AnupPilot OTP is <b>{otp}</b>. It expires soon.</p>",
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "AnupPilot/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return True, "Sent via Resend API"
            return False, f"Resend HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"[ANUPPILOT RESEND ERROR] {e.code} {e.reason}: {body}")
        return False, f"Resend {e.code}: {body}"
    except Exception as e:
        print(f"[ANUPPILOT RESEND ERROR] {e}")
        return False, str(e)

def send_otp_email(to_email, otp, smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from=None):
    if (os.getenv("RESEND_API_KEY") or "").strip():
        ok, detail = _send_via_resend(to_email, otp, smtp_from)
        if ok:
            return True, detail
    """
    Send a 6-digit OTP via SMTP (supports STARTTLS on 587 and SSL on 465).

    Returns:
        Tuple of (success: bool, message: str)
    """
    sender = (smtp_from or smtp_user or "").strip()
    port = int(smtp_port or 587)

    try:
        message = EmailMessage()
        message["Subject"] = "AnupPilot - Your Email Verification Code"
        message["From"] = sender
        message["To"] = to_email
        message.set_content(
            f"Your AnupPilot verification code is: {otp}\n\n"
            f"This code expires in 10 minutes.\n"
            f"If you did not request this code, you can safely ignore this email.\n"
        )
        message.add_alternative(
            f"""
            <div style="font-family:Inter,Arial,sans-serif;background:#0a0a0f;color:#e8e8f0;padding:24px;border-radius:8px;max-width:460px;">
              <h2 style="margin:0 0 12px;color:#00d4aa;">AnupPilot</h2>
              <p style="margin:0 0 16px;font-size:14px;color:#c8c8d8;">
                Use the 6-digit verification code below to verify your account:
              </p>
              <div style="background:#1a1a24;border:1px solid #2a2a3a;border-radius:8px;padding:16px;text-align:center;font-size:28px;font-weight:700;letter-spacing:8px;color:#00d4aa;">
                {otp}
              </div>
              <p style="margin:16px 0 0;font-size:12px;color:#8a8aa0;">
                This code expires in 10 minutes. If you didn't request it, ignore this email.
              </p>
            </div>
            """,
            subtype="html",
        )

        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(smtp_host, port, context=context, timeout=15) as server:
                server.login(smtp_user, smtp_pass)
                server.send_message(message)
        else:
            with smtplib.SMTP(smtp_host, port, timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(message)

        return True, "Verification code sent to your email."
    except Exception as exc:
        print(f"[ANUPPILOT SMTP ERROR] Failed to send OTP to {to_email}: {exc}", file=sys.stdout, flush=True)
        return False, f"Failed to send OTP email: {exc}"


def send_otp_via_terminal(otp, email=""):
    """Print OTP clearly to the terminal console in development mode."""
    print(f"\n{'=' * 60}", file=sys.stdout, flush=True)
    print("ANUPPILOT EMAIL VERIFICATION (DEV MODE)", file=sys.stdout, flush=True)
    if email:
        print(f"Email: {email}", file=sys.stdout, flush=True)
    print(f"Your 6-digit OTP: {otp}", file=sys.stdout, flush=True)
    print("Expires in 10 minutes.", file=sys.stdout, flush=True)
    print(f"{'=' * 60}\n", file=sys.stdout, flush=True)
