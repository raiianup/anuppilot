"""
AI Email Classifier for AnupPilot.
Uses Google Gemini API when GEMINI_API_KEY is configured,
with a robust regex/keyword fallback when no key is set.
"""

import json
import os
import re

VALID_EMAIL_STATUSES = {"Applied", "Shortlisted", "Interview", "Offer", "Rejected", "New"}

STOP_WORDS = {
    "the", "and", "for", "you", "your", "with", "from", "at", "our", "are",
    "this", "that", "have", "has", "will", "thank", "thanks", "dear", "hello",
    "hi", "team", "application", "interview", "internship", "job", "position",
    "role", "update", "status", "regarding", "please", "regards", "best", "new",
    "next", "round", "stage", "email", "we", "congratulations", "unfortunately",
}


def _get_setting(key: str, default: str = "") -> str:
    """Read config from Flask current_app if active, otherwise os.environ."""
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            val = current_app.config.get(key)
            if val:
                return str(val).strip()
    except Exception:
        pass
    return str(os.environ.get(key, default)).strip()


def classify_email_content(subject: str, snippet: str, user_id=None) -> dict:
    """
    Extract company_name, role, and status from a job/internship email.
    """
    combined_text = f"{subject or ''}\n{snippet or ''}".strip()
    if not combined_text:
        return {"company_name": "Unknown Company", "role": "Position", "status": "New"}

    api_key = _get_setting("GEMINI_API_KEY")
    if api_key:
        model_name = _get_setting("GEMINI_MODEL", "gemini-1.5-flash")
        return _classify_with_gemini(combined_text, api_key, model_name)

    return _classify_with_keywords(combined_text)


def _classify_with_gemini(text: str, api_key: str, model_name: str) -> dict:
    """Classify email using Google Gemini SDK, falling back to keywords on error."""
    try:
        import google.generativeai as genai

        genai.configure(api_key=api_key)
        model = genai.GenerativeModel(model_name)

        prompt = f"""
You are an AI assistant analyzing job and internship emails.
Extract strictly JSON with keys: company_name, role, status.

Rules:
- company_name: Hiring company name, or "Unknown Company" if unclear.
- role: Job or internship title, or "Position" if unclear.
- status: Strictly ONE of {{Applied, Shortlisted, Interview, Offer, Rejected, New}}.
  Use "New" only for general job alerts or outreach without application status.

Email text:
\"\"\"{text[:2000]}\"\"\"

Return ONLY valid JSON.
""".strip()

        response = model.generate_content(prompt)
        raw = (response.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()

        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            company = str(parsed.get("company_name") or "Unknown Company").strip()[:200]
            role = str(parsed.get("role") or "Position").strip()[:200]
            status = str(parsed.get("status") or "New").strip().title()
            if status not in VALID_EMAIL_STATUSES:
                status = "New"
            return {
                "company_name": company or "Unknown Company",
                "role": role or "Position",
                "status": status,
            }
    except ImportError:
        pass
    except Exception as exc:
        print(f"[ANUPPILOT GEMINI] Fallback triggered: {exc}")

    return _classify_with_keywords(text)


def _classify_with_keywords(text: str) -> dict:
    """Deterministic keyword & regex fallback classifier."""
    text_lower = text.lower()

    # Check high-signal outcomes BEFORE generic "applied" / "application"
    priority_patterns = [
        ("Rejected", [
            r"\bunfortunately\b", r"\bnot selected\b", r"\brejected\b",
            r"\bunsuccessful\b", r"\bwill not proceed\b", r"\bnot moving forward\b",
            r"\bdecided to move forward with other\b", r"\bregret to inform\b",
        ]),
        ("Offer", [
            r"\boffer letter\b", r"\bjob offer\b", r"\bemployment offer\b",
            r"\bpleased to offer\b", r"\bcongratulations.*selected\b",
            r"\boffer of employment\b", r"\bwe are delighted to offer\b",
        ]),
        ("Interview", [
            r"\binterview\b", r"\bschedule a call\b", r"\bphone screen\b",
            r"\btechnical round\b", r"\bzoom link\b", r"\bgoogle meet\b",
            r"\bhiring manager call\b",
        ]),
        ("Shortlisted", [
            r"\bshortlisted\b", r"\bpre-selected\b", r"\bmoving to the next round\b",
            r"\bselected for the next\b", r"\bcoding assessment\b", r"\bonline test\b",
            r"\bassessment link\b", r"\bfinalist\b",
        ]),
        ("Applied", [
            r"\bthank you for applying\b", r"\bthanks for applying\b",
            r"\bapplication received\b", r"\bwe received your application\b",
            r"\bsuccessfully submitted\b", r"\bapplied\b",
        ]),
    ]

    detected_status = "New"
    for status, patterns in priority_patterns:
        if any(re.search(pat, text_lower) for pat in patterns):
            detected_status = status
            break

    # Extract company name against ORIGINAL-cased text
    company_name = "Unknown Company"
    company_patterns = [
        r"(?:applying to|application to|interview (?:at|with)|offer from|from|at|join)\s+([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*){0,2})",
        r"([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*){0,2})\s+(?:Recruiting|Talent|Careers|HR)\s+Team",
    ]
    for pat in company_patterns:
        match = re.search(pat, text)
        if match:
            words = [w for w in match.group(1).strip(" .,-:").split() if w]
            while words and words[-1].lower() in STOP_WORDS:
                words.pop()
            while words and words[0].lower() in STOP_WORDS:
                words.pop(0)
            candidate = " ".join(words)
            if candidate and candidate.lower() not in STOP_WORDS and len(candidate) >= 2:
                company_name = candidate[:200]
                break

    if company_name == "Unknown Company":
        caps = re.findall(r"\b[A-Z][A-Za-z0-9&-]{2,}\b", text)
        for token in caps:
            if token.lower() not in STOP_WORDS:
                company_name = token[:200]
                break

    # Extract role title
    role = ""
    role_patterns = [
        r"(?:role|position|title)\s*[:\-]\s*([A-Za-z0-9/\s&()+-]{2,60}?)(?:[.,;\n]|at\s|with\s|$)",
        r"for\s+the\s+([A-Za-z0-9/\s&()+-]{2,60}?)\s+(?:role|position|internship|opening)",
        r"applying\s+for\s+(?:the\s+)?([A-Za-z0-9/\s&()+-]{2,60}?)(?:[.,;\n]|at\s|$)",
    ]
    for pat in role_patterns:
        match = re.search(pat, text, flags=re.IGNORECASE)
        if match:
            candidate = match.group(1).strip(" .,-:")
            if 2 <= len(candidate) <= 80:
                role = candidate.title()
                break

    if not role:
        title_match = re.search(
            r"\b((?:software|frontend|backend|full[- ]?stack|ai|ml|data|python|web|react|android|cloud)\s+(?:engineer|developer|intern|analyst|scientist)|intern|engineer|developer|analyst|designer|manager|associate)\b",
            text_lower,
        )
        if title_match:
            role = title_match.group(1).title()

    return {
        "company_name": company_name,
        "role": role or "Position",
        "status": detected_status,
    }
