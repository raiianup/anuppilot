"""
Routes and API handlers for AnupPilot.
Enforces email verification and strict per-user data isolation on every endpoint.
"""

from functools import wraps
import io
import os
import re
import sys

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from werkzeug.utils import secure_filename

from gmail_service import (
    complete_google_auth,
    disconnect_gmail,
    fetch_recent_job_emails,
    is_gmail_configured,
    is_gmail_connected,
    mark_email_as_applied,
    send_email_via_gmail,
    start_google_auth,
)
from jobs_service import get_available_jobs
from models import Application, SyncedEmail, User, VALID_STATUSES, db, utcnow

bp = Blueprint("main", __name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_RESUME_BYTES = 2 * 1024 * 1024  # 2 MB


def _is_safe_next_url(target: str | None) -> bool:
    if not target:
        return False
    return target.startswith("/") and not target.startswith("//") and "\\" not in target


def _safe_resume_path(user: User) -> str | None:
    """Resolve user's resume path only if it exists strictly inside UPLOAD_FOLDER."""
    if not user.resume_path:
        return None
    upload_root = os.path.realpath(current_app.config["UPLOAD_FOLDER"])
    resolved = os.path.realpath(user.resume_path)
    if os.path.commonpath([upload_root, resolved]) != upload_root:
        return None
    return resolved if os.path.isfile(resolved) else None


def _get_resume_bytes(user: User) -> bytes | None:
    """Read PDF resume bytes from DB first (persists on Render), else local disk."""
    if user.resume_data:
        return bytes(user.resume_data)
    path = _safe_resume_path(user)
    if path:
        with open(path, "rb") as fh:
            return fh.read()
    return None


def _compute_stats(user_id: int) -> dict:
    """Return status counts and KPI summary strictly scoped to user_id."""
    counts = {s: 0 for s in VALID_STATUSES}
    rows = Application.query.filter_by(user_id=user_id).all()
    for row in rows:
        if row.status in counts:
            counts[row.status] += 1
        else:
            counts["Applied"] += 1

    return {
        "status_counts": counts,
        "total_applied": len(rows),
        "shortlisted": counts["Shortlisted"],
        "interviews": counts["Interview"],
        "offers_count": counts["Offer"],
        "rejected_count": counts["Rejected"],
        "offers_rejected": counts["Offer"] + counts["Rejected"],
    }


def verified_required(fn):
    """Require both authenticated session and verified email."""
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_verified:
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "error": "Please verify your email first."}), 403
            session["pending_user_id"] = current_user.id
            flash("Please verify your email before accessing the dashboard.", "error")
            return redirect(url_for("main.verify_otp"))
        return fn(*args, **kwargs)
    return wrapper


# ---------- Public / Static ----------

@bp.route("/")
def index():
    if current_user.is_authenticated and current_user.is_verified:
        return redirect(url_for("main.dashboard"))
    return render_template("index.html")


@bp.route("/favicon.ico")
def favicon():
    icon_path = os.path.join(current_app.root_path, "static", "favicon-32x32.png")
    if os.path.isfile(icon_path):
        return send_from_directory(
            os.path.join(current_app.root_path, "static"),
            "favicon-32x32.png",
            mimetype="image/png",
        )
    return "", 204


@bp.route("/sw.js")
def service_worker():
    sw_path = os.path.join(current_app.root_path, "static", "sw.js")
    if os.path.isfile(sw_path):
        resp = send_from_directory(
            os.path.join(current_app.root_path, "static"),
            "sw.js",
            mimetype="application/javascript",
        )
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp
    return "", 404


# ---------- Authentication & OTP ----------

@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        if current_user.is_verified:
            return redirect(url_for("main.dashboard"))
        session["pending_user_id"] = current_user.id
        return redirect(url_for("main.verify_otp"))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if not email or not password:
            flash("Please enter both email and password.", "error")
            return render_template("login.html"), 400

        user = User.query.filter_by(email=email).first()
        if not user or not user.check_password(password):
            flash("Invalid email or password.", "error")
            return render_template("login.html"), 401

        if not user.is_verified:
            session["pending_user_id"] = user.id
            if not user.verification_otp or not user.verification_otp_expires or utcnow() > user.verification_otp_expires:
                ok, mode, detail = user.generate_and_send_otp()
                if mode == "dev":
                    flash("Verification email is not configured yet. Please contact the admin.", "error") if current_app.config.get("IS_PRODUCTION") else flash(f"Verify your email to continue. Dev OTP: {detail}", "success")
                elif ok:
                    flash("Your email is not verified yet. We sent a new OTP to your inbox.", "error")
                else:
                    flash(f"Email not verified. {detail}", "error")
            else:
                flash("Please verify your email with your 6-digit OTP first.", "error")
            return redirect(url_for("main.verify_otp"))

        login_user(user)
        next_page = request.args.get("next")
        if _is_safe_next_url(next_page):
            return redirect(next_page)
        return redirect(url_for("main.dashboard"))

    return render_template("login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated and current_user.is_verified:
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()[:120]
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if not email or not password:
            flash("Please enter both email and password.", "error")
            return render_template("register.html"), 400

        if not EMAIL_RE.match(email):
            flash("Please enter a valid email address.", "error")
            return render_template("register.html"), 400

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "error")
            return render_template("register.html"), 400

        existing = User.query.filter_by(email=email).first()
        if existing:
            if not existing.is_verified:
                session["pending_user_id"] = existing.id
                ok, mode, detail = existing.generate_and_send_otp()
                if mode == "dev":
                    flash("Email OTP service is not configured yet. Please contact the admin.", "error") if current_app.config.get("IS_PRODUCTION") else flash(f"Account already exists (unverified). Dev OTP: {detail}", "success")
                elif ok:
                    flash("Account already exists (unverified). A new OTP has been emailed.", "success")
                else:
                    flash(detail, "error")
                return redirect(url_for("main.verify_otp"))
            flash("An account with this email is already registered. Please log in.", "error")
            return render_template("register.html"), 400

        user = User(email=email, full_name=full_name, is_verified=False)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        session["pending_user_id"] = user.id
        ok, mode, detail = user.generate_and_send_otp()

        if mode == "dev":
            flash("Account created, but email OTP is not configured yet. Please contact the admin.", "error") if current_app.config.get("IS_PRODUCTION") else flash(f"Dev Mode OTP (SMTP not configured): {detail}", "success")
        elif ok:
            flash("We've sent a 6-digit verification code to your email.", "success")
        else:
            flash(f"Account created, but email failed: {detail}. Click Resend OTP to retry.", "error")

        return redirect(url_for("main.verify_otp"))

    return render_template("register.html")


@bp.route("/verify-otp", methods=["GET", "POST"])
def verify_otp():
    import os as _os
    if (_os.getenv("SKIP_EMAIL_OTP") or "").strip().lower() in ("1", "true", "yes", "on"):
        from flask import flash as _flash, redirect as _redirect
        _flash("Account created! Ab email aur password se login karo.", "success")
        return _redirect("/login")
    if current_user.is_authenticated and current_user.is_verified:
        return redirect(url_for("main.dashboard"))

    pending_id = session.get("pending_user_id")
    pending_user = db.session.get(User, int(pending_id)) if pending_id else None

    if not pending_user:
        flash("No pending verification session found. Please register or log in.", "error")
        return redirect(url_for("main.register"))

    if pending_user.is_verified:
        login_user(pending_user)
        session.pop("pending_user_id", None)
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        submitted_otp = (request.form.get("otp") or "").strip()
        if not submitted_otp.isdigit() or len(submitted_otp) != 6:
            flash("Please enter a valid 6-digit numeric OTP.", "error")
            return render_template("verify_otp.html", pending_email=pending_user.email), 400

        is_valid, reason = pending_user.verify_otp(submitted_otp)
        print(
            f"[ANUPPILOT OTP] user_id={pending_user.id} submitted={submitted_otp!r} valid={is_valid} reason={reason}",
            file=sys.stdout,
            flush=True,
        )

        if is_valid:
            login_user(pending_user)
            session.pop("pending_user_id", None)
            flash("Email verified! Welcome to AnupPilot.", "success")
            return redirect(url_for("main.dashboard"))

        if reason == "expired":
            flash("OTP expired. Click 'Resend OTP' to generate a fresh code.", "error")
        else:
            flash("Incorrect OTP. Please double-check the 6-digit code and try again.", "error")
        return render_template("verify_otp.html", pending_email=pending_user.email), 400

    return render_template("verify_otp.html", pending_email=pending_user.email)


@bp.route("/resend-otp", methods=["POST"])
def resend_otp():
    pending_id = session.get("pending_user_id")
    user = db.session.get(User, int(pending_id)) if pending_id else None
    if not user:
        flash("Session expired. Please register or log in again.", "error")
        return redirect(url_for("main.login"))

    ok, mode, detail = user.generate_and_send_otp()
    if mode == "dev":
        flash("Email OTP service is not configured yet. Please contact the admin.", "error") if current_app.config.get("IS_PRODUCTION") else flash(f"New Dev Mode OTP: {detail}", "success")
    elif ok:
        flash("A new 6-digit OTP has been sent to your email.", "success")
    else:
        flash(f"Could not send OTP: {detail}", "error")
    return redirect(url_for("main.verify_otp"))


@bp.route("/logout", methods=["GET", "POST"])
@login_required
def logout():
    logout_user()
    session.pop("pending_user_id", None)
    session.pop("google_oauth_state", None)
    flash("You have been logged out.", "success")
    return redirect(url_for("main.login"))


# ---------- Dashboard & Jobs Views ----------

@bp.route("/dashboard")
@verified_required
def dashboard():
    stats = _compute_stats(current_user.id)
    applications = (
        Application.query.filter_by(user_id=current_user.id)
        .order_by(Application.applied_date.desc(), Application.id.desc())
        .all()
    )
    synced_emails = (
        SyncedEmail.query.filter_by(user_id=current_user.id)
        .order_by(SyncedEmail.date.desc(), SyncedEmail.id.desc())
        .all()
    )
    resume_exists = bool(current_user.resume_data or _safe_resume_path(current_user))
    active_tab = request.args.get("tab", "tracker")
    if active_tab not in {"tracker", "jobs", "emails", "settings"}:
        active_tab = "tracker"

    return render_template(
        "dashboard.html",
        applications=[a.to_dict() for a in applications],
        synced_emails=[e.to_dict() for e in synced_emails],
        status_counts=stats["status_counts"],
        total_applied=stats["total_applied"],
        shortlisted=stats["shortlisted"],
        interviews=stats["interviews"],
        offers_count=stats["offers_count"],
        rejected_count=stats["rejected_count"],
        offers_rejected=stats["offers_rejected"],
        gmail_connected=is_gmail_connected(current_user.id),
        gmail_configured=is_gmail_configured(),
        resume_filename=current_user.resume_filename if resume_exists else "",
        active_tab=active_tab,
    )


@bp.route("/jobs")
@verified_required
def jobs():
    return redirect(url_for("main.dashboard", tab="jobs"))


# ---------- Applications Tracker API ----------

@bp.route("/api/applications", methods=["GET"])
@verified_required
def list_applications():
    status_filter = (request.args.get("status") or "").strip()
    search_q = (request.args.get("q") or "").strip().lower()

    query = Application.query.filter_by(user_id=current_user.id)
    if status_filter and status_filter in VALID_STATUSES:
        query = query.filter_by(status=status_filter)

    rows = query.order_by(Application.applied_date.desc(), Application.id.desc()).all()
    items = [r.to_dict() for r in rows]
    if search_q:
        items = [
            i for i in items
            if search_q in i["company"].lower()
            or search_q in i["title"].lower()
            or search_q in i["location"].lower()
        ]

    return jsonify({"success": True, "applications": items, **_compute_stats(current_user.id)})


@bp.route("/api/applications", methods=["POST"])
@verified_required
def create_application():
    data = request.get_json(silent=True) or {}
    company = (data.get("company") or "").strip()[:200]
    title = (data.get("title") or "").strip()[:200]
    location = (data.get("location") or "").strip()[:200]
    job_type = (data.get("job_type") or "Full-time").strip()[:50]
    status = (data.get("status") or "Applied").strip()
    company_email = (data.get("company_email") or "").strip()[:200]
    custom_url = (data.get("custom_url") or "").strip()[:1000]
    notes = (data.get("notes") or "").strip()[:2000]
    source = (data.get("source") or "manual").strip()[:50]

    if not company or not title:
        return jsonify({"success": False, "error": "Company and role title are required."}), 400

    if status not in VALID_STATUSES:
        status = "Applied"

    app_row = Application(
        user_id=current_user.id,
        company=company,
        title=title,
        location=location,
        job_type=job_type,
        status=status,
        company_email=company_email,
        custom_url=custom_url,
        notes=notes,
        source=source,
        resume_filename=current_user.resume_filename or "",
    )
    db.session.add(app_row)
    db.session.commit()

    return jsonify({
        "success": True,
        "application": app_row.to_dict(),
        **_compute_stats(current_user.id),
    }), 201


@bp.route("/api/applications/<int:app_id>", methods=["PUT"])
@verified_required
def update_application(app_id: int):
    app_row = Application.query.filter_by(id=app_id, user_id=current_user.id).first()
    if not app_row:
        return jsonify({"success": False, "error": "Application not found."}), 404

    data = request.get_json(silent=True) or {}
    if "company" in data:
        val = (data.get("company") or "").strip()[:200]
        if not val:
            return jsonify({"success": False, "error": "Company cannot be empty."}), 400
        app_row.company = val
    if "title" in data:
        val = (data.get("title") or "").strip()[:200]
        if not val:
            return jsonify({"success": False, "error": "Role title cannot be empty."}), 400
        app_row.title = val
    if "location" in data:
        app_row.location = (data.get("location") or "").strip()[:200]
    if "job_type" in data:
        app_row.job_type = (data.get("job_type") or "Full-time").strip()[:50]
    if "status" in data:
        status = (data.get("status") or "").strip()
        if status not in VALID_STATUSES:
            return jsonify({"success": False, "error": "Invalid status."}), 400
        app_row.status = status
    if "company_email" in data:
        app_row.company_email = (data.get("company_email") or "").strip()[:200]
    if "custom_url" in data:
        app_row.custom_url = (data.get("custom_url") or "").strip()[:1000]
    if "notes" in data:
        app_row.notes = (data.get("notes") or "").strip()[:2000]

    db.session.commit()
    return jsonify({
        "success": True,
        "application": app_row.to_dict(),
        **_compute_stats(current_user.id),
    })


@bp.route("/api/applications/<int:app_id>/status", methods=["PUT"])
@verified_required
def update_application_status(app_id: int):
    app_row = Application.query.filter_by(id=app_id, user_id=current_user.id).first()
    if not app_row:
        return jsonify({"success": False, "error": "Application not found."}), 404

    data = request.get_json(silent=True) or {}
    status = (data.get("status") or "").strip()
    if status not in VALID_STATUSES:
        return jsonify({"success": False, "error": f"Status must be one of: {', '.join(VALID_STATUSES)}"}), 400

    app_row.status = status
    db.session.commit()
    return jsonify({
        "success": True,
        "application": app_row.to_dict(),
        **_compute_stats(current_user.id),
    })


@bp.route("/api/applications/<int:app_id>", methods=["DELETE"])
@verified_required
def delete_application(app_id: int):
    app_row = Application.query.filter_by(id=app_id, user_id=current_user.id).first()
    if not app_row:
        return jsonify({"success": False, "error": "Application not found."}), 404

    db.session.delete(app_row)
    db.session.commit()
    return jsonify({"success": True, **_compute_stats(current_user.id)})


# ---------- Resume Upload / Download / Delete ----------

@bp.route("/api/resume/upload", methods=["POST"])
@verified_required
def upload_resume():
    if "resume" not in request.files:
        return jsonify({"success": False, "error": "No file selected."}), 400

    file = request.files["resume"]
    original_name = (file.filename or "").strip()
    if not original_name:
        return jsonify({"success": False, "error": "Please choose a PDF file."}), 400

    if not original_name.lower().endswith(".pdf"):
        return jsonify({"success": False, "error": "Only PDF (.pdf) files are allowed."}), 400

    raw_bytes = file.read()
    if len(raw_bytes) == 0:
        return jsonify({"success": False, "error": "The selected file is empty."}), 400
    if len(raw_bytes) > MAX_RESUME_BYTES:
        return jsonify({"success": False, "error": "File is too large. Maximum allowed size is 2 MB."}), 413
    if not raw_bytes.startswith(b"%PDF-"):
        return jsonify({"success": False, "error": "Invalid PDF file format."}), 400

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)
    save_path = os.path.join(upload_dir, f"user_{current_user.id}_resume.pdf")
    with open(save_path, "wb") as fh:
        fh.write(raw_bytes)

    safe_display = secure_filename(original_name) or "resume.pdf"
    if not safe_display.lower().endswith(".pdf"):
        safe_display += ".pdf"

    current_user.resume_filename = safe_display
    current_user.resume_path = save_path
    current_user.resume_data = raw_bytes
    db.session.commit()

    return jsonify({
        "success": True,
        "message": "Resume uploaded and saved!",
        "filename": safe_display,
        "size_bytes": len(raw_bytes),
        "download_url": url_for("main.download_resume"),
        "view_url": url_for("main.download_resume", inline=1),
    })


@bp.route("/api/resume/download", methods=["GET"])
@verified_required
def download_resume():
    pdf_bytes = _get_resume_bytes(current_user)
    if not pdf_bytes:
        return jsonify({"success": False, "error": "No resume uploaded yet."}), 404

    inline = request.args.get("inline") == "1"
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=not inline,
        download_name=current_user.resume_filename or "resume.pdf",
    )


@bp.route("/api/resume", methods=["DELETE"])
@verified_required
def delete_resume():
    path = _safe_resume_path(current_user)
    if path and os.path.isfile(path):
        os.remove(path)

    current_user.resume_filename = None
    current_user.resume_path = None
    current_user.resume_data = None
    db.session.commit()
    return jsonify({"success": True, "message": "Resume removed."})


# ---------- Profile & Settings ----------

@bp.route("/api/settings", methods=["POST"])
@verified_required
def save_settings():
    data = request.get_json(silent=True) or {}
    if "full_name" in data:
        current_user.full_name = (data.get("full_name") or "").strip()[:120]
    if "default_template" in data:
        current_user.default_template = (data.get("default_template") or "").strip()[:5000]
    if "default_signature" in data:
        current_user.default_signature = (data.get("default_signature") or "").strip()[:1000]
    db.session.commit()
    return jsonify({
        "success": True,
        "message": "Settings saved successfully.",
        "full_name": current_user.full_name or "",
        "default_template": current_user.default_template or "",
        "default_signature": current_user.default_signature or "",
    })


# ---------- Live Jobs API ----------

@bp.route("/api/jobs", methods=["GET"])
@verified_required
def api_jobs():
    query = (request.args.get("q") or "").strip()
    location = (request.args.get("location") or "India").strip()
    job_type = (request.args.get("job_type") or "").strip()
    result = get_available_jobs(query=query, location=location, job_type=job_type)
    return jsonify({"success": True, **result})


# ---------- Gmail OAuth, Sync & Direct Apply ----------

@bp.route("/auth/google")
@verified_required
def auth_google():
    ok, result, state = start_google_auth(current_user.id)
    if not ok:
        flash(result, "error")
        return redirect(url_for("main.dashboard", tab="settings"))
    session["google_oauth_state"] = state
    return redirect(result)


@bp.route("/auth/google/callback")
@verified_required
def auth_google_callback():
    if request.args.get("error"):
        flash(f"Google authorization cancelled: {request.args.get('error')}", "error")
        return redirect(url_for("main.dashboard", tab="settings"))

    expected_state = session.pop("google_oauth_state", None)
    ok, msg = complete_google_auth(current_user.id, request.url, expected_state)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("main.dashboard", tab="settings"))


@bp.route("/api/gmail/sync", methods=["POST"])
@verified_required
def api_gmail_sync():
    res = fetch_recent_job_emails(current_user.id)
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@bp.route("/api/gmail/disconnect", methods=["POST"])
@verified_required
def api_gmail_disconnect():
    disconnect_gmail(current_user.id)
    return jsonify({"success": True, "message": "Gmail disconnected."})


@bp.route("/api/gmail/emails/<int:email_id>/track", methods=["POST"])
@verified_required
def api_track_synced_email(email_id: int):
    email_row = SyncedEmail.query.filter_by(id=email_id, user_id=current_user.id).first()
    if not email_row:
        return jsonify({"success": False, "error": "Email not found."}), 404

    app_row, created = mark_email_as_applied(current_user.id, email_row)
    return jsonify({
        "success": True,
        "created": created,
        "message": "Added to Applications Tracker!" if created else "Already tracked in Applications Tracker.",
        "application": app_row.to_dict(),
        **_compute_stats(current_user.id),
    })


@bp.route("/api/apply/email", methods=["POST"])
@verified_required
def api_apply_email():
    data = request.get_json(silent=True) or {}
    to_email = (data.get("to_email") or "").strip()
    subject = (data.get("subject") or "").strip()[:300]
    body = (data.get("body") or "").strip()
    company = (data.get("company") or "Unknown Company").strip()[:200]
    title = (data.get("title") or "Position").strip()[:200]
    location = (data.get("location") or "").strip()[:200]
    job_type = (data.get("job_type") or "Full-time").strip()[:50]
    apply_url = (data.get("apply_url") or "").strip()[:1000]
    attach_resume = bool(data.get("attach_resume", True))

    if not to_email or not EMAIL_RE.match(to_email):
        return jsonify({"success": False, "error": "Please enter a valid recruiter email address."}), 400
    if not subject or not body:
        return jsonify({"success": False, "error": "Subject and email message are required."}), 400

    resume_bytes = _get_resume_bytes(current_user) if attach_resume else None
    resume_name = current_user.resume_filename if resume_bytes else None

    ok, msg = send_email_via_gmail(
        user_id=current_user.id,
        to_email=to_email,
        subject=subject,
        body=body,
        attachment_filename=resume_name,
        attachment_bytes=resume_bytes,
    )
    if not ok:
        return jsonify({"success": False, "error": msg}), 400

    app_row = Application(
        user_id=current_user.id,
        company=company,
        title=title,
        location=location,
        job_type=job_type,
        status="Applied",
        company_email=to_email,
        custom_url=apply_url,
        resume_filename=resume_name or "",
        source="direct_email",
        notes=f"Sent via 1-Click Direct Email to {to_email}",
    )
    db.session.add(app_row)
    db.session.commit()

    return jsonify({
        "success": True,
        "message": msg,
        "application": app_row.to_dict(),
        **_compute_stats(current_user.id),
    })


@bp.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@bp.route("/privacy")
def privacy():
    return render_template("privacy.html")


@bp.route("/terms")
def terms():
    return render_template("terms.html")
