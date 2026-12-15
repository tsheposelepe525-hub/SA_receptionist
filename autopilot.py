import os
import re
import json
import asyncio
import smtplib
import imaplib
import email as py_email
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone
import httpx
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://onrender.com").rstrip("/")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "Slick2026").strip()
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").strip()
OWNER_REPORT_EMAIL = os.getenv("OWNER_REPORT_EMAIL", SMTP_EMAIL).strip()
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()
AUTOPILOT_TARGETS = os.getenv("AUTOPILOT_TARGETS", "Plumbers|Johannesburg South,Hair Salons|Alberton").strip()

supabase: Client | None = create_client(SUPABASE_URL, SUPABASE_KEY) if (SUPABASE_URL and SUPABASE_KEY) else None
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
    return f"{base}-{datetime.now(timezone.utc).strftime('%M%S')}"

def clean_json(raw: str) -> str:
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s*```$", "", cleaned).strip()

def send_email_sync(to_email: str, subject: str, body_html: str) -> bool:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not to_email:
        print(f"[DRY RUN] To: {to_email} | {subject}")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"Thabang at Slick Studio AI <{SMTP_EMAIL}>"
        msg["To"] = to_email
        msg.attach(MIMEText(body_html, "html"))
        with smtplib.SMTP_SSL("https://gmail.com", 465) as server:
            server.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
            server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
        return True
    except Exception as e:
        print(f"SMTP error to {to_email}: {e}")
        return False

def notify_owner(title: str, details_html: str):
    if not OWNER_REPORT_EMAIL:
        return
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    html = (
        f"<div style='font-family:sans-serif;max-width:600px;border:1px solid #cbd5e1;border-radius:10px;padding:18px;'>"
        f"<h2 style='margin-top:0;color:#047857;'>Slick Studio AI — Activity Update</h2>"
        f"<p style='font-size:12px;color:#64748b;'>{ts}</p><h3>{title}</h3>"
        f"<div>{details_html}</div>"
        f"<hr/><p style='font-size:12px;'>Admin: <a href='{APP_BASE_URL}/admin?key={ADMIN_SECRET}'>{APP_BASE_URL}/admin</a></p></div>"
    )
    send_email_sync(OWNER_REPORT_EMAIL, f"[AI Receptionist Report] {title}", html)

async def execute_outreach_batch(category: str, city: str, limit: int = 5) -> dict:
    if not supabase or not gemini_client or not SERPER_API_KEY:
        return {"pitched": 0}
    query = f'"{category}" "{city}" "@gmail.com" OR "@co.za" contact'
    async with httpx.AsyncClient(timeout=20.0) as client:
        s_res = await client.post(
            "https://serper.dev",
            headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
            json={"q": query, "gl": "za", "num": 15},
        )
        organic = s_res.json().get("organic", [])
    extract_prompt = (
        f"Extract real South African businesses in {city} ({category}) with a valid public email from:\n{json.dumps(organic)}\n"
        f'Return ONLY a JSON list of up to {limit} items: [{{"business_name":"...","contact_email":"...","website_url":"...","sample_services":"3 services with ZAR estimates"}}]'
    )
    ai_extract = gemini_client.models.generate_content(model="gemini-2.5-flash", contents=extract_prompt)
    found = json.loads(clean_json(ai_extract.text))
    pitched = []
    for biz in found[:limit]:
        email_addr = biz.get("contact_email", "").strip().lower()
        if not email_addr or "@" not in email_addr:
            continue
        if supabase.table("outreach_prospects").select("id").eq("contact_email", email_addr).execute().data:
            continue
        slug = make_slug(biz["business_name"])
        demo_link = f"{APP_BASE_URL}/b/{slug}?demo=1"
        supabase.table("receptionist_businesses").insert({
            "slug": slug,
            "owner_email": email_addr,
            "access_pin": "1234",
            "business_name": biz["business_name"],
            "category": category,
            "city": city,
            "whatsapp_number": "+27000000000",
            "operating_hours": "Mon-Fri 08:00-17:00, Sat 08:00-13:00",
            "services_and_prices": biz.get("sample_services", f"Standard {category} Service"),
            "subscription_status": "demo",
        }).execute()
        subj = f"Quick question about {biz['business_name']} bookings"
        body = (
            f"<p>Hi {biz['business_name']} team,</p>"
            f"<p>I'm Thabang, a local developer in Johannesburg. I built a working 24/7 AI receptionist preview for {biz['business_name']} so you can capture bookings and price questions automatically after hours.</p>"
            f"<p>Test how it chats with your customers here:<br><a href='{demo_link}'>{demo_link}</a></p>"
            f"<p>Would you like me to customize it with your exact price list and WhatsApp number?</p>"
            f"<p>Kind regards,<br>Thabang<br>Slick Studio AI</p>"
            f"<p style='font-size:11px;color:#64748b;'>Sent to your publicly listed business contact under POPIA. Reply STOP to opt out.</p>"
        )
        sent = send_email_sync(email_addr, subj, body)
        supabase.table("outreach_prospects").insert({
            "business_name": biz["business_name"],
            "category": category,
            "city": city,
            "contact_email": email_addr,
            "website_url": biz.get("website_url", ""),
            "demo_slug": slug,
            "outreach_status": "sent" if sent else "queued_dry_run",
            "last_email_subject": subj,
            "last_contacted_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        pitched.append(f"<li><strong>{biz['business_name']}</strong> ({email_addr}) — <a href='{demo_link}'>Demo</a></li>")
        if sent:
            await asyncio.sleep(25)
    if pitched:
        notify_owner(f"Outreach Batch Sent: {len(pitched)} Businesses ({category} in {city})", f"<ul>{''.join(pitched)}</ul>")
    return {"pitched": len(pitched)}

def check_inbox_and_auto_reply() -> dict:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not gemini_client or not supabase:
        return {"replied": 0}
    logs = []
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
            if any(w in body_text.strip().lower() for w in ["stop", "unsubscribe", "remove me", "not interested"]):
                supabase.table("outreach_prospects").update({"outreach_status": "unsubscribed"}).eq("id", p["id"]).execute()
                logs.append(f"<p><strong>{p['business_name']}</strong> ({sender}) opted out. Marked unsubscribed.</p>")
                continue
            act_link = f"{APP_BASE_URL}/?slug={p['demo_slug']}"
            prompt = (
                f"You are Thabang from Slick Studio AI in Johannesburg. {p['business_name']} replied: '{body_text[:1000]}'. "
                f"Offer: R100 first month, then R250/mo via Paystack (cancel anytime). Activation link: {act_link}. "
                "Write a warm HTML email reply."
            )
            ai_reply = gemini_client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
            send_email_sync(sender, f"Re: {subject}", ai_reply.text)
            supabase.table("outreach_prospects").update({"outreach_status": "replied"}).eq("id", p["id"]).execute()
            logs.append(f"<p><strong>{p['business_name']}</strong> ({sender})<br><em>Feedback:</em> \"{body_text[:250].strip()}\"<br><em>AI replied automatically.</em></p>")
        
    except Exception as e:
        print(f"Inbox sync warning: {e}")
    if logs:
        notify_owner(f"Business Feedback & AI Auto-Replies ({len(logs)} Handled)", "".join(logs))
    return {"replied": len(logs)}

async def autopilot_worker():
    idx = 0
    targets = [t.strip() for t in AUTOPILOT_TARGETS.split(",") if "|" in t]
    await asyncio.sleep(30)
    while True:
        try:
            check_inbox_and_auto_reply()
            if targets:
                cat, city = targets[idx % len(targets)].split("|", 1)
                await execute_outreach_batch(cat.strip(), city.strip(), limit=5)
                idx += 1
        except Exception as e:
            print(f"Autopilot error: {e}")
        await asyncio.sleep(4 * 3600)

