import os, json, asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from autopilot import (
    supabase, gemini_client, make_slug, clean_json,
    send_email_sync, notify_owner, execute_outreach_batch,
    check_inbox_and_auto_reply, autopilot_worker, ADMIN_SECRET
)

PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
PAYSTACK_PUBLIC_KEY = os.getenv("PAYSTACK_PUBLIC_KEY", "").strip()
PAYSTACK_PLAN_CODE = os.getenv("PAYSTACK_PLAN_CODE", "").strip()
AUTOPILOT_ENABLED = os.getenv("AUTOPILOT_ENABLED", "false").lower() == "true"

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(autopilot_worker()) if AUTOPILOT_ENABLED else None
    yield
    if task:
        task.cancel()

app = FastAPI(title="AI Receptionist SA", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")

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

@app.get("/health")
async def health_check():
    return {"status": "ok", "autopilot": AUTOPILOT_ENABLED}

@app.get("/", response_class=HTMLResponse)
async def landing(request: Request, slug: str = ""):
    prefill = None
    if supabase and slug:
        res = supabase.table("receptionist_businesses").select("*").eq("slug", slug).execute()
        if res.data:
            prefill = res.data[0]
    return templates.TemplateResponse(request=request, name="landing.html", context={"paystack_public_key": PAYSTACK_PUBLIC_KEY, "demo_mode": not bool(PAYSTACK_PUBLIC_KEY and supabase), "prefill": prefill})

@app.post("/api/create-business")
async def create_business(payload: BusinessSignup):
    if not supabase:
        raise HTTPException(status_code=500, detail="Supabase not configured.")
    if payload.existing_slug:
        supabase.table("receptionist_businesses").update({
            "owner_email": payload.owner_email.strip(), "access_pin": payload.access_pin.strip(),
            "business_name": payload.business_name.strip(), "category": payload.category.strip(),
            "city": payload.city.strip(), "whatsapp_number": payload.whatsapp_number.strip(),
            "operating_hours": payload.operating_hours.strip(), "services_and_prices": payload.services_and_prices.strip(),
        }).eq("slug", payload.existing_slug).execute()
        return JSONResponse(content={"status": "updated", "slug": payload.existing_slug, "email": payload.owner_email.strip()})

    slug = make_slug(payload.business_name)
    record = {
        "slug": slug, "owner_email": payload.owner_email.strip(), "access_pin": payload.access_pin.strip(),
        "business_name": payload.business_name.strip(), "category": payload.category.strip(), "city": payload.city.strip(),
        "whatsapp_number": payload.whatsapp_number.strip(), "operating_hours": payload.operating_hours.strip(),
        "services_and_prices": payload.services_and_prices.strip(), "subscription_status": "pending",
    }
    res = supabase.table("receptionist_businesses").insert(record).execute()
    if not res.data:
        raise HTTPException(status_code=500, detail="Failed to save business.")
    return JSONResponse(content={"status": "created", "slug": slug, "email": record["owner_email"]})

@app.post("/api/activate-subscription")
async def activate_subscription(payload: VerifySubscriptionRequest):
    if not supabase:
        raise HTTPException(status_code=500, detail="Supabase not configured.")
    if not PAYSTACK_SECRET_KEY or payload.reference.startswith("DEMO_"):
        supabase.table("receptionist_businesses").update({"subscription_status": "active", "paystack_reference": payload.reference}).eq("slug", payload.slug).execute()
        notify_owner("New Business Activated (Demo)", f"<p>Slug: <strong>{payload.slug}</strong></p>")
        return JSONResponse(content={"status": "active", "slug": payload.slug})

    headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(f"https://paystack.co{payload.reference}", headers=headers)
        result = res.json()

    if res.status_code != 200 or not result.get("status"):
        raise HTTPException(status_code=400, detail="Could not verify R100 payment.")
    tx = result.get("data", {})
    if tx.get("status") != "success" or tx.get("amount", 0) < 10000:
        raise HTTPException(status_code=400, detail="Payment incomplete or below R100.")

    cust_code = tx.get("customer", {}).get("customer_code")
    auth_code = tx.get("authorization", {}).get("authorization_code")
    if PAYSTACK_PLAN_CODE and cust_code and auth_code:
        start_next = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post("https://paystack.co", json={"customer": cust_code, "plan": PAYSTACK_PLAN_CODE, "authorization": auth_code, "start_date": start_next}, headers=headers)
        except Exception as e:
            print(f"Subscription warning: {e}")

    supabase.table("receptionist_businesses").update({"subscription_status": "active", "paystack_reference": payload.reference}).eq("slug", payload.slug).execute()
    notify_owner("NEW PAYING SUBSCRIBER! (R100 Paid -> R250/mo Scheduled)", f"<p>Slug: <strong>{payload.slug}</strong><br>Ref: {payload.reference}</p>")
    return JSONResponse(content={"status": "active", "slug": payload.slug})

@app.get("/b/{slug}", response_class=HTMLResponse)
async def public_receptionist(request: Request, slug: str, demo: int = 0):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("*").eq("slug", slug).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Business receptionist not found.")
    return templates.TemplateResponse(request=request, name="receptionist.html", context={"biz": res.data[0], "is_demo": bool(demo)})

@app.post("/api/chat")
async def chat_with_receptionist(payload: ChatRequest):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("*").eq("slug", payload.slug).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Business not found.")
    biz = res.data[0]
    if biz.get("subscription_status") not in ("active", "demo"):
        return JSONResponse(content={"reply": f"Hi! {biz['business_name']}'s receptionist is awaiting activation. WhatsApp: {biz['whatsapp_number']}", "lead_captured": False})

    sys_prompt = f"You are the 24/7 AI Receptionist for {biz['business_name']} ({biz['category']}) in {biz['city']}. Hours: {biz['operating_hours']}. Services & Prices:\n{biz['services_and_prices']}\nAnswer accurately using ONLY the info above. Collect Name, Phone, Service, and Preferred Time. When all 4 are collected, set \"lead_captured\": true. Return ONLY valid JSON: {{\"reply\":\"...\",\"lead_captured\":false,\"lead\":{{\"customer_name\":\"\",\"customer_phone\":\"\",\"service_requested\":\"\",\"preferred_time\":\"\"}}}}"
    conv = "\n".join([f"{m['role'].upper()}: {m['text']}" for m in payload.history[-6:]])
    reply_text = f"Hi! Welcome to {biz['business_name']}. Share your name, phone number, service needed, and preferred time to book."
    lead_captured = False

    if gemini_client:
        try:
            ai_res = gemini_client.models.generate_content(model="gemini-2.5-flash", contents=f"{sys_prompt}\n\n{conv}\nCUSTOMER: {payload.message}")
            parsed = json.loads(clean_json(ai_res.text))
            reply_text = parsed.get("reply", reply_text)
            ld = parsed.get("lead", {})
            if parsed.get("lead_captured") and ld.get("customer_name") and ld.get("customer_phone"):
                supabase.table("receptionist_leads").insert({"business_slug": payload.slug, "customer_name": ld["customer_name"], "customer_phone": ld["customer_phone"], "service_requested": ld.get("service_requested", "General Inquiry"), "preferred_time": ld.get("preferred_time", "ASAP")}).execute()
                lead_captured = True
                summary = f"<p><strong>Business:</strong> {biz['business_name']}<br><strong>Customer:</strong> {ld['customer_name']} ({ld['customer_phone']})<br><strong>Service:</strong> {ld.get('service_requested','General')}<br><strong>Time:</strong> {ld.get('preferred_time','ASAP')}</p>"
                send_email_sync(biz["owner_email"], f"New Booking Lead: {ld['customer_name']}", summary)
                notify_owner(f"Customer Lead Captured for {biz['business_name']}", summary)
        except Exception as e:
            print(f"AI chat error: {e}")
    return JSONResponse(content={"reply": reply_text, "lead_captured": lead_captured})

@app.get("/dashboard/{slug}", response_class=HTMLResponse)
async def owner_dashboard(request: Request, slug: str, pin: str = ""):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("*").eq("slug", slug).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Business not found.")
    biz = res.data[0]
    auth = (pin == biz["access_pin"])
    leads = supabase.table("receptionist_leads").select("*").eq("business_slug", slug).order("created_at", desc=True).execute().data if auth else []
    return templates.TemplateResponse(request=request, name="dashboard.html", context={"biz": biz, "authenticated": auth, "leads": leads or [], "pin": pin})

@app.post("/api/update-business")
async def update_business(payload: UpdateBusinessRequest):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database not connected.")
    res = supabase.table("receptionist_businesses").select("access_pin").eq("slug", payload.slug).execute()
    if not res.data or res.data[0]["access_pin"] != payload.access_pin:
        raise HTTPException(status_code=403, detail="Invalid PIN.")
    supabase.table("receptionist_businesses").update({"operating_hours": payload.operating_hours.strip(), "services_and_prices": payload.services_and_prices.strip(), "whatsapp_number": payload.whatsapp_number.strip()}).eq("slug", payload.slug).execute()
    return JSONResponse(content={"status": "updated"})

@app.get("/admin", response_class=HTMLResponse)
async def admin_portal(request: Request, key: str = ""):
    auth = (key == ADMIN_SECRET)
    prospects = supabase.table("outreach_prospects").select("*").order("created_at", desc=True).limit(50).execute().data if (auth and supabase) else []
    businesses = supabase.table("receptionist_businesses").select("*").order("created_at", desc=True).limit(50).execute().data if (auth and supabase) else []
    return templates.TemplateResponse(request=request, name="admin.html", context={"authenticated": auth, "key": key, "prospects": prospects or [], "businesses": businesses or []})

@app.post("/api/admin/run-outreach")
async def run_automated_outreach(payload: OutreachCampaignRequest):
    if payload.admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized.")
    res = await execute_outreach_batch(payload.category, payload.city, payload.limit)
    return JSONResponse(content={"status": "completed", "pitched": res["pitched"]})

@app.post("/api/admin/auto-reply-inbox")
async def auto_reply_inbox(payload: AutoReplyRequest):
    if payload.admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Unauthorized.")
    res = check_inbox_and_auto_reply()
    return JSONResponse(content={"status": "checked", "replied": res["replied"]})
