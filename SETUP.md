# AnupPilot Setup Guide

## 1. Local Setup (Bina kisi API key ke turant chalao)
PowerShell mein `D:\Code\job tracker` folder ke andar:
```powershell
py -3.11 -m pip install -r requirements.txt
py -3.11 test_app.py
py -3.11 app.py
```
Ab browser mein open karo: **`http://127.0.0.1:5001`**

- Local dev mode mein OTP **terminal + screen** dono par dikhega.
- Resume upload, tracker CRUD, Table/Kanban toggle, Settings template sab bina API keys ke chalega.

## 2. Optional `.env` Keys (Copy `.env.example` → `.env`)
- **Real Email OTP:** `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` (Gmail ke liye 16-digit App Password use karo).
- **Gemini AI Classification:** `GEMINI_API_KEY` (Google AI Studio se). Key na ho to smart keyword fallback chalta hai.
- **Live Jobs:** `RAPIDAPI_KEY` (JSearch) **ya** `ADZUNA_APP_ID` + `ADZUNA_APP_KEY` (India jobs).
- **Gmail Sync & 1-Click Direct Apply:** Google Cloud Console se OAuth 2.0 Web Client `credentials.json` project root mein rakho (ya `.env` mein `GOOGLE_CLIENT_ID` + `GOOGLE_CLIENT_SECRET` set karo). Authorized redirect URI: `http://127.0.0.1:5001/auth/google/callback`

## 3. Production Deploy (Render / PostgreSQL)
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `gunicorn app:app`
- **Env Vars:** `SECRET_KEY`, `DATABASE_URL` (PostgreSQL), `GOOGLE_REDIRECT_URI` (HTTPS production callback), plus optional SMTP/Gemini/Jobs keys.
