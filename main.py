import os
import re
import json
import smtplib
import imaplib
import email as py_email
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

app = FastAPI(title="AI Receptionist SA")
templates = Jinja2Templates(directory="templates")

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
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()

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

class BusinessSignup(BaseModel):
    business_name: str
    category: str
    city: str
    owner_email: str
    whatsapp_number: str
    operating_hours: str
    services_and_prices: str
    access_pin: str
    existing_slug: str | None = None

class VerifySubscriptionRequest(BaseModel):
    slug: str
    reference: str

class ChatRequest(BaseModel):
    slug: str
    message: str
    history: list[dict] = []

class UpdateBusinessRequest(BaseModel):
    slug: str
    access_pin: str
    operating_hours: str
    services_and_prices: str
    whatsapp_number: str

class OutreachCampaignRequest(BaseModel):
    admin_secret: str
    category: str
    city: str
    limit: int = 5

class AutoReplyRequest(BaseModel):
    admin_secret: str

def make_slug(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9\s-]", "", name.lower()).strip()
    base = re.sub(r"[\s_-]+", "-", clean) or "business"
    suffix = datetime.now(timezone.utc).strftime("%M%S")
    return f"{base}-{suffix}"

def clean_json(raw: str) -> str:
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()

def send_proposal_email(to_email: str, subject: str, body_html: str) -> bool:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD:
        print(f"[DRY RUN EMAIL] To: {to_email} | Subject: {subject}")
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Slick Studio AI <{SMTP_EMAIL}>"
    msg["To"] = to_email
    msg.attach(MIMEText(body_html, "html"))
    with smtplib.SMTP_SSL("https://gmail.com", 465) as server:
        server.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
        server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
    return True

@app.get("/", response_class=HTMLResponse)
async def landing(request: Request, slug: str = ""):
    prefill = None
    if supabase and slug:
        res = supabase.table("receptionist_businesses").select("*").eq("slug", slug).execute()
        if res.data:
            prefill = res.data[0]
    return templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            "paystack_public_key": PAYSTACK_PUBLIC_KEY,
            "demo_mode": not bool(PAYSTACK_PUBLIC_KEY and supabase),
            "prefill": prefill,
        },
    )

@app.post("/api/create-business")
async def create_business(payload: BusinessSignup):
    if not supabase:
        raise HTTPException(status_code=500, detail="Supabase is not configured on the server.")
    if payload.existing_slug:
        supabase.table("receptionist_businesses").update({
            "owner_email": payload.owner_email.strip(),
            "access_pin": payload.access_pin.strip(),
            "business_name": payload.business_name.strip(),
            "category": payload.category.strip(),
            "city": payload.city.strip(),
            "whatsapp_number": payload.whatsapp_number.strip(),
            "operating_hours": payload.operating_hours.strip(),
            "services_and_prices": payload.services_and_prices.strip(),
        }).eq("slug", payload.existing_slug).execute()
        return JSONResponse(content={"status": "updated", "slug": payload.existing_slug, "email": payload.owner_email.strip()})

    slug = make_slug(payload.business_name)
    record = {
        "slug": slug,
        "owner_email": payload.owner_email.strip(),
        "access_pin": payload.access_pin.strip(),
        "business_name": payload.business_name.strip(),
        "category": payload.category.strip(),
        "city": payload.city.strip(),
        "whatsapp_number": payload.whatsapp_number.strip(),
        "operating_hours": payload.operating_hours.strip(),
        "services_and_prices": payload.services_and_prices.strip(),
        "subscription_status": "pending",
    }
    res = supabase.table("receptionist_businesses").insert(record).execute()
    if not res.data:
        raise HTTPException(status_code=500, detail="Failed to save business profile.")
    return JSONResponse(content={"status": "created", "slug": slug, "email": record["owner_email"]})

@app.post("/api/activate-subscription")
async def activate_subscription(payload: VerifySubscriptionRequest):
    if not supabase:
        raise HTTPException(status_code=500, detail="Supabase not configured.")
    if not PAYSTACK_SECRET_KEY or payload.reference.startswith("DEMO_"):
        supabase.table("receptionist_businesses").update({
            "subscription_status": "active",
            "paystack_reference": payload.reference,
        }).eq("slug", payload.slug).execute()
        return JSONResponse(content={"status": "active", "slug": payload.slug})

    verify_base = "https://paystack.co"
    headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(verify_base + payload.reference, headers=headers)
        result = res.json()

    if res.status_code != 200 or not result.get("status"):
        raise HTTPException(status_code=400, detail="Could not verify R100 payment with Paystack.")

    tx = result.get("data", {})
    if tx.get("status") != "success" or tx.get("amount", 0) < 10000:
        raise HTTPException(status_code=400, detail="Payment incomplete or below R100.")

    customer_code = tx.get("customer", {}).get("customer_code")
    auth_code = tx.get("authorization", {}).get("authorization_code")
    if PAYSTACK_PLAN_CODE and customer_code and auth_code:
        start_next_month = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sub_payload = {
            "customer": customer_code,
            "plan": PAYSTACK_PLAN_CODE,
            "authorization": auth_code,
            "start_date": start_next_month,
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post("https://paystack.co", json=sub_payload, headers=headers)
        except Exception as e:
            print(f"Subscription scheduling warning: {e}")

    supabase.table("receptionist_businesses").update({
        "subscription_status": "active",
        "paystack_reference": payload.reference,
    }).eq("slug", payload.slug).execute()
    return JSONResponse(content={"status": "active", "slug": payload.slug})

@app.get("/b/{slug}", response_class=HTMLResponse)
async def public_receptionist(request: Request, slug: str, demo: int = 0):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("*").eq("slug", slug).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Business receptionist not found.")
    return templates.TemplateResponse(
        request=request,
        name="receptionist.html",
        context={"biz": res.data[0], "is_demo": bool(demo)},
    )

@app.post("/api/chat")
async def chat_with_receptionist(payload: ChatRequest):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("*").eq("slug", payload.slug).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Business not found.")
    biz = res.data[0]

    if biz.get("subscription_status") not in ("active", "demo"):
        return JSONResponse(content={
            "reply": f"Hi! {biz['business_name']}'s online receptionist is currently awaiting activation. Contact us on WhatsApp at {biz['whatsapp_number']}.",
            "lead_captured": False,
        })

    system_prompt = (
        f"You are the friendly 24/7 AI Receptionist for {biz['business_name']} ({biz['category']}) in {biz['city']}.\n"
        f"Hours: {biz['operating_hours']}\nServices & Prices:\n{biz['services_and_prices']}\n"
        "Answer questions accurately using ONLY the info above. Collect Customer Name, Phone Number, Service Needed, and Preferred Time. "
        'When all 4 are collected, set "lead_captured": true. Return ONLY valid JSON: '
        '{"reply": "...", "lead_captured": false, "lead": {"customer_name": "", "customer_phone": "", "service_requested": "", "preferred_time": ""}}'
    )
