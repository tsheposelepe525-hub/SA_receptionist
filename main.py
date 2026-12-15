import os
import re
import json
import asyncio
import smtplib
import imaplib
import email as py_email
from contextlib import asynccontextmanager
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
PAYSTACK_PUBLIC_KEY = os.getenv("PAYSTACK_PUBLIC_KEY", "").strip()
PAYSTACK_PLAN_CODE = os.getenv("PAYSTACK_PLAN_CODE", "").strip()

APP_BASE_URL = os.getenv("APP_BASE_URL", "https://onrender.com").rstrip("/")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "Slick2026").strip()
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").strip()
OWNER_REPORT_EMAIL = os.getenv("OWNER_REPORT_EMAIL", SMTP_EMAIL).strip()
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()

# Autopilot config (comma-separated "Category|City" pairs)
AUTOPILOT_ENABLED = os.getenv("AUTOPILOT_ENABLED", "false").lower() == "true"
AUTOPILOT_TARGETS = os.getenv(
    "AUTOPILOT_TARGETS",
    "Plumbers|Johannesburg South,Hair Salons|Alberton,Driving Schools|Soweto,Mechanics|Pretoria"
).strip()

supabase: Client | None = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

gemini_client = None
if GEMINI_API_KEY:
    try:
        from google import genai
        gemini_client = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        print(f"Gemini init warning: {e}")

def make_slug(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9\s-]", "", name.lower()).strip()
    base = re.sub(r"[\s_-]+", "-", clean) or "business"
    suffix = datetime.now(timezone.utc).strftime("%M%S")
    return f"{base}-{suffix}"

def clean_json(raw: str) -> str:
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()

def send_email_sync(to_email: str, subject: str, body_html: str) -> bool:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not to_email:
        print(f"[DRY RUN EMAIL] To: {to_email} | Subject: {subject}")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"Slick Studio AI <{SMTP_EMAIL}>"
        msg["To"] = to_email
        msg.attach(MIMEText(body_html, "html"))
        with smtplib.SMTP_SSL("https://gmail.com", 465) as server:
            server.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
            server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
        return True
    except Exception as e:
        print(f"SMTP send error to {to_email}: {e}")
        return False

def notify_owner(event_title: str, details_html: str):
    """Sends an instant activity/feedback report to your personal email."""
    if not OWNER_REPORT_EMAIL:
        return
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    html = f"""
    <div style="font-family:sans-serif; max-width:600px; border:1px solid #cbd5e1; border-radius:10px; padding:18px;">
      <h2 style="margin-top:0; color:#047857;">Slick Studio AI — Activity Update</h2>
      <p style="font-size:13px; color:#64748b;">Time: {timestamp}</p>
      <h3>{event_title}</h3>
      <div style="font-size:14px; line-height:1.5; color:#1e293b;">{details_html}</div>
      <hr style="border:none; border-top:1px solid #e2e8f0; margin:16px 0;" />
      <p style="font-size:12px; color:#64748b;">Open Admin Control Panel: <a href="{APP_BASE_URL}/admin?key={ADMIN_SECRET}">{APP_BASE_URL}/admin</a></p>
    </div>
    """
    send_email_sync(OWNER_REPORT_EMAIL, f"[AI Receptionist Report] {event_title}", html)

async def execute_outreach_batch(category: str, city: str, limit: int = 5) -> dict:
    if not supabase or not gemini_client or not SERPER_API_KEY:
        return {"pitched": 0, "details": ["Missing Supabase, Gemini, or Serper API key."]}

    query = f'"{category}" "{city}" "@gmail.com" OR "@co.za" contact'
    async with httpx.AsyncClient(timeout=20.0) as client:
        s_res = await client.post(
            "https://serper.dev",
            headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
            json={"q": query, "gl": "za", "num": 15},
        )
        organic = s_res.json().get("organic", [])

    extract_prompt = (
        f"Extract real South African businesses in {city} ({category}) that have a valid public email address from:\n"
        f"{json.dumps(organic)}\n"
        f'Return ONLY a JSON list of up to {limit} objects: '
        '[{"business_name": "...", "contact_email": "...", "website_url": "...", "sample_services": "3 typical services with realistic ZAR estimates"}]'
    )
    ai_extract = gemini_client.models.generate_content(model="gemini-2.5-flash", contents=extract_prompt)
    found_businesses = json.loads(clean_json(ai_extract.text))

    pitched_list = []
    for biz in found_businesses[:limit]:
        email_addr = biz.get("contact_email", "").strip().lower()
        if not email_addr or "@" not in email_addr:
            continue

        existing = supabase.table("outreach_prospects").select("id").eq("contact_email", email_addr).execute()
        if existing.data:
            continue

        slug = make_slug(biz["business_name"])
        demo_link = f"{APP_BASE_URL}/b/{slug}?demo=1"
        activate_link = f"{APP_BASE_URL}/?slug={slug}"

        supabase.table("receptionist_businesses").insert({
            "slug": slug,
            "owner_email": email_addr,
            "access_pin": "1234",
            "business_name": biz["business_name"],
            "category": category,
            "city": city,
            "whatsapp_number": "+27000000000",
            "operating_hours": "Mon-Fri 08:00-17:00, Sat 08:00-13:00",
            "services_and_prices": biz.get("sample_services", f"Standard {category} Consultation - Contact for quote"),
            "subscription_status": "demo",
        }).execute()

        subject = f"I built a 24/7 AI Receptionist demo for {biz['business_name']}"
        html_body = (
            f"<p>Hi {biz['business_name']} Team,</p>"
            f"<p>I noticed your business in {city} and built a working <strong>24/7 AI Receptionist &amp; Booking Assistant</strong> "
            f"tailored specifically for <strong>{biz['business_name']}</strong> so you never miss a customer message after hours.</p>"
            f"<p><strong>Test your live AI demo right now:</strong> <a href='{demo_link}'>{demo_link}</a></p>"
            f"<p>If you like it, customize your prices and activate it for just <strong>R100 for your first month</strong> "
            f"(then R250/month, cancel anytime): <a href='{activate_link}'>{activate_link}</a></p>"
            f"<p>Simply reply to this email if you have any questions!</p>"
            f"<p>Best regards,<br><strong>Slick Studio AI</strong></p>"
        )

        sent = send_email_sync(email_addr, subject, html_body)
        supabase.table("outreach_prospects").insert({
            "business_name": biz["business_name"],
            "category": category,
            "city": city,
            "contact_email": email_addr,
            "website_url": biz.get("website_url", ""),
            "demo_slug": slug,
            "outreach_status": "sent" if sent else "queued_dry_run",
            "last_email_subject": subject,
            "last_contacted_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        pitched_list.append(f"<li><strong>{biz['business_name']}</strong> ({email_addr}) — <a href='{demo_link}'>Demo</a></li>")

    if pitched_list:
        notify_owner(
            f"Outreach Batch Sent: {len(pitched_list)} New Businesses Pitched ({category} in {city})",
            f"<p>Your AI outreach engine discovered and emailed:</p><ul>{''.join(pitched_list)}</ul>"
        )

    return {"pitched": len(pitched_list), "details": pitched_list}

def check_inbox_and_auto_reply() -> dict:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not gemini_client or not supabase:
        return {"replied": 0, "feedback": []}

    replied_logs = []
    try:
        mail = imaplib.IMAP4_SSL("https://gmail.com")
        mail.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
        mail.select("inbox")
        _, search_data = mail.search(None, "UNSEEN")

        for num in search_data[0].split():
            _, data = mail.fetch(num, "(RFC822)")
            raw_msg = py_email.message_from_bytes(data[0][1])
            sender = py_email.utils.parseaddr(raw_msg["From"])[1].lower()
            subject = raw_msg["Subject"] or "AI Receptionist Inquiry"

            prospect = supabase.table("outreach_prospects").select("*").eq("contact_email", sender).execute()
            if not prospect.data:
                continue

            p = prospect.data[0]
            body_text = ""
            if raw_msg.is_multipart():
                for part in raw_msg.walk():
                    if part.get_content_type() == "text/plain":
                        body_text = part.get_payload(decode=True).decode(errors="ignore")
                        break
            else:
                body_text = raw_msg.get_payload(decode=True).decode(errors="ignore")

            activate_link = f"{APP_BASE_URL}/?slug={p['demo_slug']}"
            reply_prompt = (
                f"You are the helpful sales assistant for Slick Studio AI in South Africa. "
                f"A pitched business ({p['business_name']}) replied: '{body_text[:1000]}'. "
