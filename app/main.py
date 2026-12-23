"""AgentPay Guardian: controlled, sandbox-only demonstration."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, ConfigDict

load_dotenv()
ROOT = Path(__file__).resolve().parent.parent
SANDBOX = "https://api-m.sandbox.paypal.com"
DB = os.getenv("DB_PATH", str(ROOT / "agentpay.db"))
PUBLIC = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://localhost:8000").rstrip("/")
parsed = urlparse(PUBLIC)
LOCAL = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
if not (parsed.netloc and (LOCAL or parsed.scheme == "https") and not parsed.path and not parsed.query and not parsed.fragment and not parsed.username and not parsed.password):
    raise RuntimeError("PUBLIC_BASE_URL must be an HTTPS origin (HTTP localhost is allowed)")
if os.getenv("PAYPAL_BASE", SANDBOX).rstrip("/") != SANDBOX:
    raise RuntimeError("Only PayPal sandbox is supported")
PASSWORD = os.getenv("DEMO_PASSWORD", "")
if len(PASSWORD) < 16:
    raise RuntimeError("Set DEMO_PASSWORD to at least 16 characters")
MERCHANT = os.getenv("PAYPAL_MERCHANT_ID", "").strip()
if not LOCAL and not re.fullmatch(r"[A-Z0-9]{13}", MERCHANT):
    raise RuntimeError("Configure the sandbox business PAYPAL_MERCHANT_ID (13 characters)")
COOKIE = "__Host-guardian" if not LOCAL else "guardian_local"
SESSION_TTL = 8 * 3600
CREATE_WINDOW = 30 * 60
STALE = 120
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CATALOG = [
    {"id":"focus","name":"FocusBoard Pro","merchant":"Demo Productivity Studio","price":"12.00","category":"productivity","trust":92,"subscription":True,"description":"Task boards, calendars, focus timers"},
    {"id":"notes","name":"NoteNest Plus","merchant":"Demo Notes Company","price":"8.00","category":"productivity","trust":86,"subscription":True,"description":"Searchable notes and organization"},
    {"id":"team","name":"TeamFlow Starter","merchant":"Demo Teamware","price":"19.00","category":"productivity","trust":78,"subscription":True,"description":"Collaborative projects and shared documents"},
    {"id":"design","name":"PixelCraft Kit","merchant":"Demo Design Lab","price":"24.00","category":"design","trust":90,"subscription":False,"description":"Design templates and reusable assets"},
    {"id":"course","name":"CodePath Mini Course","merchant":"Demo Learning Hub","price":"15.00","category":"learning","trust":95,"subscription":False,"description":"Self-paced programming course"},
]
app = FastAPI(title="AgentPay Guardian", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)

@contextmanager
def db():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def init_db():
    Path(DB).parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        # Use separate tables: preserve but never expose legacy unauthenticated rows.
        c.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, owner TEXT NOT NULL,
          csrf TEXT NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS login_failures(ts INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS proposals_v2(
          id TEXT PRIMARY KEY, owner TEXT NOT NULL, item_id TEXT NOT NULL,
          amount TEXT NOT NULL, currency TEXT NOT NULL, merchant_id TEXT NOT NULL,
          budget TEXT NOT NULL, query TEXT NOT NULL, status TEXT NOT NULL,
          create_key TEXT NOT NULL UNIQUE, capture_key TEXT NOT NULL UNIQUE,
          paypal_order TEXT UNIQUE, approval_url TEXT, capture_id TEXT UNIQUE,
          created INTEGER NOT NULL, updated INTEGER NOT NULL, first_create INTEGER,
          capture_started INTEGER, note TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS proposals_owner ON proposals_v2(owner,created);
        CREATE TABLE IF NOT EXISTS ai_usage(id INTEGER PRIMARY KEY CHECK(id=1), calls INTEGER NOT NULL);
        INSERT OR IGNORE INTO ai_usage VALUES(1,0);
        """)
init_db()

@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.update({
        "Cache-Control":"no-store", "X-Content-Type-Options":"nosniff",
        "Referrer-Policy":"no-referrer", "X-Frame-Options":"DENY",
        "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'; connect-src 'self'",
    })
    if not LOCAL:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response

def now(): return int(time.time())
def digest(token): return hashlib.sha256(token.encode()).hexdigest()

def session(request):
    raw = request.cookies.get(COOKIE, "")
    if not raw or len(raw) > 128:
        raise HTTPException(401, "Sign in to the private demo")
    with db() as c:
        row = c.execute("SELECT * FROM sessions WHERE token_hash=? AND expires>?", (digest(raw), now())).fetchone()
    if not row:
        raise HTTPException(401,"Session expired; sign in")
    return row

def origin(request):
    if request.headers.get("origin") != PUBLIC:
        raise HTTPException(403,"Request origin not allowed")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403,"Cross-site request blocked")

def mutation(request):
    origin(request)
    s = session(request)
    if not hmac.compare_digest(request.headers.get("x-csrf-token",""),s["csrf"]):
        raise HTTPException(403,"Invalid CSRF token")
    return s

class Login(BaseModel):
    password: str = Field(max_length=256)
class Analyze(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=3,max_length=500)
    budget: Decimal = Field(gt=0,le=10000,decimal_places=2)
class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_id: uuid.UUID
class Capture(Proposal):
    token: str = Field(min_length=1,max_length=64)

@app.get("/")
def index(): return FileResponse(ROOT/"static"/"index.html")
@app.get("/app.js")
def js(): return FileResponse(ROOT/"static"/"app.js",media_type="application/javascript")
@app.get("/style.css")
def css(): return FileResponse(ROOT/"static"/"style.css",media_type="text/css")
@app.get("/health")
def health():
    with db() as c: c.execute("SELECT 1").fetchone()
    return {"ok":True,"mode":"sandbox"}

@app.post("/api/login")
def login(payload:Login, request:Request, response:Response):
    origin(request)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM login_failures WHERE ts<?",(now()-60,))
        if c.execute("SELECT count(*) FROM login_failures").fetchone()[0] >= 10:
            return JSONResponse({"detail":"Too many attempts. Wait one minute."},status_code=429)
        if not hmac.compare_digest(payload.password.encode(),PASSWORD.encode()):
            c.execute("INSERT INTO login_failures VALUES(?)",(now(),))
            return JSONResponse({"detail":"Invalid demo password"},status_code=401)
        raw=secrets.token_urlsafe(32)
        csrf=secrets.token_urlsafe(32)
        c.execute("DELETE FROM sessions WHERE expires<=?",(now(),))
        old = request.cookies.get(COOKIE, "")
        # Keep this browser's history on re-login while its prior session remains valid.
        previous = c.execute("SELECT owner FROM sessions WHERE token_hash=?",(digest(old),)).fetchone() if old else None
        if old: c.execute("DELETE FROM sessions WHERE token_hash=?",(digest(old),))
        owner=previous["owner"] if previous else str(uuid.uuid4())
        c.execute("INSERT INTO sessions VALUES(?,?,?,?)",(digest(raw),owner,csrf,now()+SESSION_TTL))
    response.set_cookie(COOKIE,raw,max_age=SESSION_TTL,httponly=True,secure=not LOCAL,samesite="lax",path="/")
    return {"csrf":csrf}

@app.get("/api/session")
def get_session(request:Request): return {"csrf":session(request)["csrf"]}
@app.post("/api/logout")
def logout(request:Request,response:Response):
    s=mutation(request)
    with db() as c: c.execute("DELETE FROM sessions WHERE token_hash=?",(s["token_hash"],))
    response.delete_cookie(COOKIE,path="/",secure=not LOCAL,httponly=True,samesite="lax")
    return {"ok":True}
@app.get("/api/catalog")
def catalog(request:Request):
    session(request)
    return CATALOG

async def ai_explanation(query,items):
    key=os.getenv("OPENAI_API_KEY","")
    # Paid mode must be explicitly enabled; bounded total attempts per database.
    if not key or os.getenv("ENABLE_AI","false").lower()!="true": return None
    limit=min(100,max(0,int(os.getenv("AI_CALL_LIMIT","50"))))
    with db() as c:
        if c.execute("UPDATE ai_usage SET calls=calls+1 WHERE id=1 AND calls<?",(limit,)).rowcount != 1: return None
    payload={"model":"gpt-4.1-mini","temperature":0.2,"max_tokens":160,"messages":[
        {"role":"system","content":"Summarize tradeoffs from provided fictional catalog facts only. No live claims or payment instructions. Two sentences."},
        {"role":"user","content":json.dumps({"request":query,"items":items})}]}
    try:
        async with httpx.AsyncClient(timeout=12,trust_env=False) as client:
            r=await client.post("https://api.openai.com/v1/chat/completions",headers={"Authorization":f"Bearer {key}"},json=payload)
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
    except (httpx.HTTPError,KeyError,IndexError,ValueError,TypeError): return None

@app.post("/api/analyze")
async def analyze(req:Analyze,request:Request):
    s=mutation(request)
    words=set(re.findall(r"[a-z]+",req.query.lower()))
    category="design" if words & {"design","template","graphic"} else "learning" if words & {"course","learn","coding","programming"} else "productivity"
    ranked=sorted((p for p in CATALOG if p["category"]==category and Decimal(p["price"])<=req.budget),key=lambda p:(-p["trust"],Decimal(p["price"])))
    if not ranked: return {"recommendations":[],"reason":"No matching item within budget.","proposal_id":None,"warnings":[],"mode":"rules"}
    p=ranked[0]; pid=str(uuid.uuid4()); t=now()
    with db() as c:
        c.execute("""INSERT INTO proposals_v2(id,owner,item_id,amount,currency,merchant_id,budget,query,status,create_key,capture_key,created,updated)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(pid,s["owner"],p["id"],p["price"],"USD",MERCHANT,str(req.budget),req.query,"PROPOSED",str(uuid.uuid4()),str(uuid.uuid4()),t,t))
    explanation=await ai_explanation(req.query,ranked[:3])
    return {"recommendations":ranked[:3],"selected":p,"proposal_id":pid,"reason":explanation or f"{p['name']} fits your budget. Trust scores are synthetic demo values.","warnings":["Fictional catalog; one-time sandbox payment only. No recurring billing or goods fulfilled."],"mode":"llm" if explanation else "rules"}

def owned(c,pid,s):
    row=c.execute("SELECT * FROM proposals_v2 WHERE id=? AND owner=?",(str(pid),s["owner"])).fetchone()
    if not row: raise HTTPException(404,"Proposal not found")
    return row

def change(pid,old,new,note="",**fields):
    with db() as c:
        assignments=", ".join(["status=?","updated=?","note=?"]+[f"{k}=?" for k in fields])
        return c.execute(f"UPDATE proposals_v2 SET {assignments} WHERE id=? AND status=?",(new,now(),note,*fields.values(),pid,old)).rowcount==1

def setup_payment(row):
    if not re.fullmatch(r"[A-Z0-9]{13}",MERCHANT) or MERCHANT!=row["merchant_id"]:
        raise HTTPException(503,"Configure the expected sandbox merchant ID and create a new proposal")
    if not os.getenv("PAYPAL_CLIENT_ID") or not os.getenv("PAYPAL_CLIENT_SECRET"):
        raise HTTPException(503,"Sandbox API credentials are not configured")

class PayPalError(Exception): pass

async def paypal_token(client):
    r=await client.post(SANDBOX+"/v1/oauth2/token",auth=(os.environ["PAYPAL_CLIENT_ID"],os.environ["PAYPAL_CLIENT_SECRET"]),data={"grant_type":"client_credentials"})
    if r.status_code!=200: raise PayPalError("Sandbox authentication failed")
    return r.json()["access_token"]

async def paypal(client,token,method,path,body=None,key=None):
    headers={"Authorization":"Bearer "+token,"Accept":"application/json"}
    if key: headers["PayPal-Request-Id"]=key
    if method=="POST": headers["Prefer"]="return=representation"
    r=await client.request(method,SANDBOX+path,headers=headers,json=body)
    if r.status_code not in (200,201): raise PayPalError(f"PayPal returned HTTP {r.status_code}; check merchant activity")
    return r.json()

def check_money(value,row):
    try: return value["currency_code"]==row["currency"] and Decimal(value["value"])==Decimal(row["amount"])
    except (KeyError,TypeError,InvalidOperation): return False

def check_order(data,row):
    units=data.get("purchase_units",[])
    if data.get("id")!=row["paypal_order"] or data.get("intent")!="CAPTURE" or len(units)!=1:
        raise PayPalError("Order identity, intent or purchase units do not match")
    unit=units[0]
    if unit.get("reference_id")!=row["id"] or not check_money(unit.get("amount",{}),row) or unit.get("payee",{}).get("merchant_id")!=row["merchant_id"]:
        raise PayPalError("Order reference, USD amount or payee does not match")
    return unit

def completed_capture(data,row):
    unit=check_order(data,row)
    captures=unit.get("payments",{}).get("captures",[])
    if data.get("status")!="COMPLETED" or len(captures)!=1:
        raise PayPalError("Exactly one completed capture is required")
    cap=captures[0]
    if cap.get("status")!="COMPLETED" or not check_money(cap.get("amount",{}),row) or not ID_RE.fullmatch(str(cap.get("id",""))):
        raise PayPalError("Capture status, amount, currency or ID does not match")
    return cap["id"]

def approval_link(data):
    for link in data.get("links",[]):
        if link.get("rel") not in ("approve","payer-action"): continue
        href=link.get("href",""); u=urlparse(href)
        if u.scheme=="https" and u.netloc=="www.sandbox.paypal.com" and u.path.startswith("/"):
            return href
    raise PayPalError("No valid sandbox approval link")

@app.post("/api/checkout")
async def checkout(req:Proposal,request:Request):
    s=mutation(request); pid=str(req.proposal_id); t=now()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=owned(c,pid,s); setup_payment(row)
        if row["status"]=="AWAITING_APPROVAL" and row["approval_url"]:
            return {"approval_url":row["approval_url"],"order_id":row["paypal_order"]}
        if row["paypal_order"] or row["status"] not in ("PROPOSED","CREATE_REVIEW","CREATING"):
            raise HTTPException(409,"Order cannot be created again; reconcile instead")
        if row["status"]=="CREATING" and t-row["updated"]<STALE:
            raise HTTPException(409,"Order creation is in progress")
        if row["first_create"] is not None and t-row["first_create"]>=CREATE_WINDOW:
            raise HTTPException(409,"Create retry window ended. Check PayPal activity; do not blindly create another order.")
        if Decimal(row["amount"])>Decimal(row["budget"]): raise HTTPException(409,"Budget policy rejected purchase")
        c.execute("UPDATE proposals_v2 SET status='CREATING',updated=?,first_create=COALESCE(first_create,?),note='' WHERE id=?",(t,t,pid))
    try:
        item=next(x for x in CATALOG if x["id"]==row["item_id"])
        body={"intent":"CAPTURE","purchase_units":[{"reference_id":pid,"description":item["name"],"amount":{"currency_code":row["currency"],"value":row["amount"]}}],"payment_source":{"paypal":{"experience_context":{"return_url":PUBLIC+"/api/return?"+urlencode({"proposal_id":pid}),"cancel_url":PUBLIC+"/?cancelled=1","user_action":"PAY_NOW"}}}}
        async with httpx.AsyncClient(timeout=20,trust_env=False) as client:
            token=await paypal_token(client)
            data=await paypal(client,token,"POST","/v2/checkout/orders",body,row["create_key"])
            order_id=data.get("id","")
            if not ID_RE.fullmatch(order_id): raise PayPalError("Invalid order ID")
            # Keep the order ID even if link or verification fails.
            if not change(pid,"CREATING","CREATING",paypal_order=order_id):
                raise PayPalError("Creation state changed")
            order_row=dict(row); order_row["paypal_order"]=order_id
            details=await paypal(client,token,"GET",f"/v2/checkout/orders/{order_id}")
            check_order(details,order_row)
            approve=approval_link(data)
            if not change(pid,"CREATING","AWAITING_APPROVAL",approval_url=approve):
                raise PayPalError("Creation state changed")
            return {"approval_url":approve,"order_id":order_id}
    except (PayPalError,httpx.HTTPError,ValueError,KeyError,TypeError,sqlite3.IntegrityError) as exc:
        change(pid,"CREATING","CREATE_REVIEW","Creation unconfirmed. Use same-proposal retry only if no order ID and within 30 minutes; otherwise reconcile.")
        raise HTTPException(502,"Order creation not verified. Check history before retrying.") from exc

@app.get("/api/return")
def payment_return(proposal_id:uuid.UUID,token:str=""):
    # No state change on GET. Browser invokes authenticated CSRF-protected capture POST.
    if not ID_RE.fullmatch(token): raise HTTPException(400,"Invalid PayPal order token")
    return RedirectResponse("/?"+urlencode({"proposal_id":str(proposal_id),"token":token}),status_code=303)

@app.post("/api/capture")
async def capture(req:Capture,request:Request):
    s=mutation(request); pid=str(req.proposal_id)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=owned(c,pid,s); setup_payment(row)
        if req.token!=row["paypal_order"]: raise HTTPException(409,"Order token mismatch")
        if row["status"]=="COMPLETED": return {"status":"COMPLETED","capture_id":row["capture_id"]}
        if row["status"]!="AWAITING_APPROVAL": raise HTTPException(409,"Capture unavailable; reconcile order")
        c.execute("UPDATE proposals_v2 SET status='CAPTURING',updated=?,capture_started=?,note='' WHERE id=?",(now(),now(),pid))
    try:
        async with httpx.AsyncClient(timeout=20,trust_env=False) as client:
            token=await paypal_token(client)
            path=f"/v2/checkout/orders/{row['paypal_order']}"
            order=await paypal(client,token,"GET",path)
            check_order(order,row)
            if order.get("status")!="COMPLETED":
                if order.get("status")!="APPROVED":
                    change(pid,"CAPTURING","AWAITING_APPROVAL","Buyer approval not confirmed",capture_started=None)
                    raise HTTPException(409,"Buyer approval not confirmed; continue in PayPal")
                await paypal(client,token,"POST",path+"/capture",{},row["capture_key"])
                order=await paypal(client,token,"GET",path)
            cap=completed_capture(order,row)
        if not change(pid,"CAPTURING","COMPLETED",capture_id=cap):
            raise PayPalError("Capture state changed")
        return {"status":"COMPLETED","capture_id":cap}
    except (PayPalError,httpx.HTTPError,ValueError,KeyError,TypeError,sqlite3.IntegrityError) as exc:
        change(pid,"CAPTURING","REVIEW_REQUIRED","Capture not independently confirmed. Reconcile; never automatically recapture.")
        raise HTTPException(502,"Capture unconfirmed. Use Reconcile in history; do not pay again.") from exc

@app.post("/api/reconcile")
async def reconcile(req:Proposal,request:Request):
    s=mutation(request); pid=str(req.proposal_id)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=owned(c,pid,s); setup_payment(row)
        if not row["paypal_order"]: raise HTTPException(409,"No known order ID; check sandbox merchant dashboard")
        if row["status"] in ("CREATING","CAPTURING","RECONCILING") and now()-row["updated"]<STALE:
            raise HTTPException(409,"Operation in progress; wait two minutes")
        prior=row["status"]
        c.execute("UPDATE proposals_v2 SET status='RECONCILING',updated=? WHERE id=?",(now(),pid))
    try:
        async with httpx.AsyncClient(timeout=20,trust_env=False) as client:
            token=await paypal_token(client)
            order=await paypal(client,token,"GET",f"/v2/checkout/orders/{row['paypal_order']}")
        check_order(order,row)
        if order.get("status")=="COMPLETED":
            cap=completed_capture(order,row)
            change(pid,"RECONCILING","COMPLETED",capture_id=cap)
            return {"status":"COMPLETED","capture_id":cap}
        # Never resume a possibly attempted capture automatically.
        if row["capture_started"] is None and order.get("status") in ("CREATED","PAYER_ACTION_REQUIRED","APPROVED"):
            if order.get("status")=="APPROVED":
                change(pid,"RECONCILING","AWAITING_APPROVAL","Buyer approval verified. Use Resume capture to finish.")
            else:
                approve=approval_link(order)
                change(pid,"RECONCILING","AWAITING_APPROVAL",approval_url=approve)
            return {"status":"AWAITING_APPROVAL"}
        change(pid,"RECONCILING","REVIEW_REQUIRED","PayPal does not confirm a completed capture. Review merchant dashboard; no automatic retry.")
        return {"status":"REVIEW_REQUIRED"}
    except (PayPalError,httpx.HTTPError,ValueError,KeyError,TypeError,sqlite3.IntegrityError) as exc:
        change(pid,"RECONCILING","COMPLETED" if prior=="COMPLETED" else "REVIEW_REQUIRED","Reconciliation failed; verify in PayPal dashboard.")
        raise HTTPException(502,"Could not independently verify order") from exc

@app.get("/api/history")
def history(request:Request):
    s=session(request)
    with db() as c:
        rows=c.execute("""SELECT id,item_id,amount,currency,status,paypal_order,capture_id,note,created,updated,first_create,capture_started,approval_url
          FROM proposals_v2 WHERE owner=? ORDER BY created DESC,rowid DESC LIMIT 50""",(s["owner"],)).fetchall()
    out=[]
    for row in rows:
        x=dict(row)
        x["item"]=next(p for p in CATALOG if p["id"]==x["item_id"])
        x["can_retry_create"]=not x["paypal_order"] and (x["status"] in ("PROPOSED","CREATE_REVIEW") or (x["status"]=="CREATING" and now()-x["updated"]>=STALE)) and (x["first_create"] is None or now()-x["first_create"]<CREATE_WINDOW)
        out.append(x)
    return out
