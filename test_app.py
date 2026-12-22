"""
Comprehensive isolated automated test suite for AnupPilot.
Uses a temporary SQLite database, uploads folder, and tokens folder
so it NEVER touches or pollutes your real anuppilot.db or uploads/.

Run with:
    py -3.11 test_app.py
"""

import io
import os
import shutil
import tempfile
import unittest
from datetime import timedelta

# Point DATABASE_URL to an isolated temp file BEFORE importing app module
_TMP_DIR = tempfile.mkdtemp(prefix="anuppilot_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP_DIR, 'module_init.db')}"
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_USER"] = ""
os.environ["SMTP_PASS"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["RAPIDAPI_KEY"] = ""
os.environ["ADZUNA_APP_ID"] = ""
os.environ["ADZUNA_APP_KEY"] = ""

from app import create_app, db
from ai_classifier import classify_email_content
from models import Application, SyncedEmail, User, utcnow


class AnupPilotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="anuppilot_case_")
        self.uploads = os.path.join(self.tmpdir, "uploads")
        self.tokens = os.path.join(self.tmpdir, "tokens")
        self.db_path = os.path.join(self.tmpdir, "test.db")

        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
            "UPLOAD_FOLDER": self.uploads,
            "TOKEN_FOLDER": self.tokens,
            "GOOGLE_CLIENT_ID": "",
            "GOOGLE_CLIENT_SECRET": "",
        })
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _register_and_verify(self, email, password="password123", name="Test User"):
        r = self.client.post(
            "/register",
            data={"full_name": name, "email": email, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 302, f"Expected redirect from /register, got {r.status_code}")
        self.assertIn("/verify-otp", r.headers["Location"])

        with self.app.app_context():
            user = User.query.filter_by(email=email.lower()).first()
            self.assertIsNotNone(user)
            self.assertFalse(user.is_verified)
            self.assertIsNotNone(user.verification_otp)
            self.assertEqual(len(user.verification_otp), 6)
            otp = user.verification_otp
            uid = user.id

        # Wrong OTP must return 400 error
        r_bad = self.client.post("/verify-otp", data={"otp": "000000" if otp != "000000" else "999999"})
        self.assertEqual(r_bad.status_code, 400)
        self.assertIn(b"Incorrect OTP", r_bad.data)

        # Correct OTP logs in and redirects to /dashboard
        r_ok = self.client.post("/verify-otp", data={"otp": otp}, follow_redirects=False)
        self.assertEqual(r_ok.status_code, 302)
        self.assertIn("/dashboard", r_ok.headers["Location"])
        return uid

    def test_01_public_routes_and_favicon(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/register").status_code, 200)
        self.assertIn(self.client.get("/favicon.ico").status_code, (200, 204))
        self.assertEqual(self.client.get("/does-not-exist-xyz").status_code, 404)

    def test_02_full_auth_otp_expiry_login_logout(self):
        # Unverified user cannot log in directly
        self.client.post("/register", data={"email": "unv@example.com", "password": "password123"})
        r_login_blocked = self.client.post(
            "/login", data={"email": "unv@example.com", "password": "password123"}, follow_redirects=False
        )
        self.assertEqual(r_login_blocked.status_code, 302)
        self.assertIn("/verify-otp", r_login_blocked.headers["Location"])

        # Expired OTP must be rejected
        with self.app.app_context():
            u = User.query.filter_by(email="unv@example.com").first()
            otp = u.verification_otp
            u.verification_otp_expires = utcnow() - timedelta(minutes=2)
            db.session.commit()
        r_exp = self.client.post("/verify-otp", data={"otp": otp})
        self.assertEqual(r_exp.status_code, 400)
        self.assertIn(b"expired", r_exp.data.lower())

        # Resend generates fresh OTP & verifies cleanly
        self.client.post("/resend-otp")
        with self.app.app_context():
            u = User.query.filter_by(email="unv@example.com").first()
            fresh_otp = u.verification_otp
        r_ok = self.client.post("/verify-otp", data={"otp": fresh_otp}, follow_redirects=True)
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn(b"Applications Tracker", r_ok.data)

        # Logout via POST works
        r_out = self.client.post("/logout", follow_redirects=False)
        self.assertEqual(r_out.status_code, 302)
        self.assertIn("/login", r_out.headers["Location"])

        # Wrong password rejected
        r_wrong_pw = self.client.post("/login", data={"email": "unv@example.com", "password": "wrong"})
        self.assertEqual(r_wrong_pw.status_code, 401)
        self.assertIn(b"Invalid email or password", r_wrong_pw.data)

        # Right password redirects to dashboard
        r_good_pw = self.client.post(
            "/login", data={"email": "unv@example.com", "password": "password123"}, follow_redirects=False
        )
        self.assertEqual(r_good_pw.status_code, 302)
        self.assertIn("/dashboard", r_good_pw.headers["Location"])

    def test_03_resume_upload_download_validation_delete(self):
        self._register_and_verify("resume@example.com")

        # Reject non-PDF
        r_txt = self.client.post(
            "/api/resume/upload",
            data={"resume": (io.BytesIO(b"hello world"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_txt.status_code, 400)

        # Reject fake PDF (bad magic bytes)
        r_fake = self.client.post(
            "/api/resume/upload",
            data={"resume": (io.BytesIO(b"not a real pdf"), "fake.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_fake.status_code, 400)

        # Valid PDF upload
        sample_pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
        r_up = self.client.post(
            "/api/resume/upload",
            data={"resume": (io.BytesIO(sample_pdf), "Anup_Resume.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_up.status_code, 200)
        data = r_up.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["filename"], "Anup_Resume.pdf")

        # Persists on reload
        r_dash = self.client.get("/dashboard")
        self.assertIn(b"Anup_Resume.pdf", r_dash.data)

        # Download returns actual bytes
        r_dl = self.client.get("/api/resume/download")
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.data, sample_pdf)

        # Delete removes file and clears DB
        r_del = self.client.delete("/api/resume")
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(self.client.get("/api/resume/download").status_code, 404)

    def test_04_applications_crud_settings_and_fallbacks(self):
        self._register_and_verify("crud@example.com")

        # Create
        r_c = self.client.post(
            "/api/applications",
            json={"company": "Acme Corp", "title": "Python Intern", "job_type": "Internship", "status": "Applied"},
        )
        self.assertEqual(r_c.status_code, 201)
        app_id = r_c.get_json()["application"]["id"]

        # Update status
        r_s = self.client.put(f"/api/applications/{app_id}/status", json={"status": "Interview"})
        self.assertEqual(r_s.status_code, 200)
        self.assertEqual(r_s.get_json()["interviews"], 1)

        # Update fields
        r_u = self.client.put(f"/api/applications/{app_id}", json={"location": "Remote", "notes": "Round 1 Friday"})
        self.assertEqual(r_u.status_code, 200)
        self.assertEqual(r_u.get_json()["application"]["location"], "Remote")

        # Settings persist on reload
        r_set = self.client.post(
            "/api/settings",
            json={"full_name": "Anup Rai", "default_template": "Hi {company}", "default_signature": "Best, Anup"},
        )
        self.assertEqual(r_set.status_code, 200)
        self.assertIn(b"Hi {company}", self.client.get("/dashboard").data)

        # Live jobs fallback without keys
        r_jobs = self.client.get("/api/jobs?q=python")
        self.assertEqual(r_jobs.status_code, 200)
        self.assertEqual(r_jobs.get_json()["source"], "fallback")

        # Gmail graceful errors without credentials/connection
        self.assertEqual(self.client.post("/api/gmail/sync").status_code, 400)
        r_oauth = self.client.get("/auth/google", follow_redirects=False)
        self.assertEqual(r_oauth.status_code, 302)
        self.assertIn("/dashboard", r_oauth.headers["Location"])
        self.assertEqual(
            self.client.post(
                "/api/apply/email",
                json={"to_email": "hr@acme.com", "subject": "Hi", "body": "Applying", "company": "Acme", "title": "Intern"},
            ).status_code,
            400,
        )

        # Delete
        self.assertEqual(self.client.delete(f"/api/applications/{app_id}").status_code, 200)
        self.assertEqual(self.client.get("/api/applications").get_json()["total_applied"], 0)

    def test_05_multi_user_isolation(self):
        # User A creates application + resume
        self._register_and_verify("alice@example.com")
        r_c = self.client.post(
            "/api/applications", json={"company": "SecretCo", "title": "AI Intern", "status": "Offer"}
        )
        alice_app_id = r_c.get_json()["application"]["id"]
        self.client.post(
            "/api/resume/upload",
            data={"resume": (io.BytesIO(b"%PDF-1.4\nAlice%%EOF"), "alice.pdf")},
            content_type="multipart/form-data",
        )
        self.client.post("/logout")

        # User B must NOT see or touch User A's data
        self._register_and_verify("bob@example.com")
        bob_apps = self.client.get("/api/applications").get_json()
        self.assertEqual(bob_apps["total_applied"], 0)
        self.assertEqual(bob_apps["status_counts"]["Offer"], 0)

        self.assertEqual(self.client.put(f"/api/applications/{alice_app_id}/status", json={"status": "Rejected"}).status_code, 404)
        self.assertEqual(self.client.put(f"/api/applications/{alice_app_id}", json={"company": "Hacked"}).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/applications/{alice_app_id}").status_code, 404)
        self.assertEqual(self.client.get("/api/resume/download").status_code, 404)

    def test_06_classifier_and_composite_unique_email(self):
        res_rej = classify_email_content(
            "Update on your application at Stripe",
            "Thank you for your application. Unfortunately we will not proceed to the next round.",
        )
        self.assertEqual(res_rej["status"], "Rejected")
        self.assertIn("Stripe", res_rej["company_name"])

        res_int = classify_email_content(
            "Interview invitation from Google",
            "We would like to schedule a call for the Software Engineer Intern role.",
        )
        self.assertEqual(res_int["status"], "Interview")
        self.assertIn("Google", res_int["company_name"])

        # Same message_id allowed across two distinct users
        with self.app.app_context():
            u1 = User(email="e1@example.com", is_verified=True)
            u1.set_password("password123")
            u2 = User(email="e2@example.com", is_verified=True)
            u2.set_password("password123")
            db.session.add_all([u1, u2])
            db.session.commit()

            db.session.add(SyncedEmail(user_id=u1.id, message_id="shared-msg-1", subject="Hello"))
            db.session.add(SyncedEmail(user_id=u2.id, message_id="shared-msg-1", subject="Hello"))
            db.session.commit()
            self.assertEqual(SyncedEmail.query.count(), 2)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AnupPilotTestCase)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    shutil.rmtree(_TMP_DIR, ignore_errors=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
