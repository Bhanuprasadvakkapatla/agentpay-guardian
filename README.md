# AgentPay Guardian 2.0 — controlled Render demo

Upgraded from the original AgentPay Guardian FastAPI/SQLite MVP. Sandbox-only purchasing recommendations, an authenticated browser session, PayPal order creation and buyer approval, independent verification of captured payments, and read-only PayPal reconciliation.

**Do not use this app for real payments.** The catalog, trust scores and prices are fictional; purchases are single sandbox charges; no goods or recurring subscriptions are created. No live PayPal endpoint is allowed. The application is a private, single-instance demo, not a production financial service.

## 1. Run on your Mac

Extract this ZIP into a NEW folder; do not overwrite your working V1 `.env` or database. Keep the original ZIP and DB. In Terminal, inside the extracted `agentpay-guardian` directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

Copy the generated password into `DEMO_PASSWORD`. Copy the *sandbox* client ID and secret from your existing REST app, and the **sandbox business merchant ID** into `PAYPAL_MERCHANT_ID`. Find the ID in the business sandbox account profile/account settings or its account ID in the developer dashboard; confirm it belongs to the same business account that owns your API app. It is not the Client ID, account email, buyer ID or password. Expected ID format is 13 uppercase letters/digits.

```dotenv
DEMO_PASSWORD=<random password of at least 16 characters>
PAYPAL_CLIENT_ID=<your existing sandbox REST client ID>
PAYPAL_CLIENT_SECRET=<your existing sandbox REST secret>
PAYPAL_MERCHANT_ID=<13-character sandbox business merchant ID>
PAYPAL_BASE=https://api-m.sandbox.paypal.com
PUBLIC_BASE_URL=http://localhost:8000
DB_PATH=agentpay.db
ENABLE_AI=false
OPENAI_API_KEY=
AI_CALL_LIMIT=50
```

Never paste secrets into chat or put them in GitHub. Keep .env ignored. Start:

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Visit **http://localhost:8000** (use the exact origin; 127.0.0.1 is not the same browser origin). Log in with the demo password, enter "Find a productivity tool", budget 15, and approve the $12 sandbox recommendation. Use the **personal sandbox buyer** for PayPal approval. Wait for the app to verify the capture; do not refresh the checkout at PayPal repeatedly.

## 2. Verify your existing V1 capture (read-only)

Use the original order ID from V1's history (or your Sandbox business account activity). In the V2 directory with .env configured:

```bash
python scripts/verify_order.py YOUR_ORDER_ID --amount 12.00
```

Replace 12.00 with the actual approved USD amount. Optional `--reference YOUR_PROPOSAL_ID` checks the stored reference. Exit 0 / VERIFIED means the PayPal GET response matched order ID, intent, final status, expected merchant, order amount/currency, and exactly one completed capture with matching amount/currency. This authenticates with PayPal and **does not create or capture an order**. It also works after a local session or DB is lost. A failed verification requires manual review. The app never prints credentials or raw payer details.

V1 records are retained if you deliberately reuse its database, but not shown to V2 sessions because V1 had no ownership information. Do not move the old database into Git. For the first V2 payment, use a new proposal and treat it as a separate sandbox transaction.

## 3. Deploy to Render

1. Create a private GitHub repository (or your intended public hackathon repository after reviewing all tracked files). From this directory check no .env, .db, .sqlite or credentials are staged:
   ```bash
   git init
   git add .
   git status --short
   git diff --cached --stat
   git commit -m "Harden AgentPay Guardian sandbox demo"
   git branch -M main
   git remote add origin https://github.com/YOUR_USERNAME/agentpay-guardian.git
   git push -u origin main
   ```
2. Render dashboard → **New → Blueprint** → connect the repo. The included `render.yaml` defaults to a Free web service, one Uvicorn worker, /health, generated demo password and optional AI disabled. Supply the three merchant sandbox secrets when prompted. Render supplies RENDER_EXTERNAL_URL automatically; if you need a custom public origin, set PUBLIC_BASE_URL to that exact HTTPS origin (no trailing path).
3. After deployment, copy the actual HTTPS service URL and the generated DEMO_PASSWORD from Render Environment. Share the password only with authorized demo reviewers. Do not publish it in README, video or Devpost.
4. For manual creation instead of Blueprint: Python, build `pip install -r requirements.txt`, start `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1 --no-access-log`, health `/health`; set the env vars above except use the deployed origin and an appropriate DB path. Do not set PUBLIC_BASE_URL to localhost in production.
5. Open your actual deployed URL and /health. Sign in. Run a new sandbox checkout, then use Reconcile on the completed row. Verify independently with the CLI or business dashboard. Do not retry if a checkout is uncertain, and do not use a real PayPal account.

### Persistence decision: free preview vs stable demo

Render Free has an ephemeral filesystem, may idle after 15 minutes, and can restart at any time. The included Free blueprint costs no planned compute fees within Render's Free limits, but database, sessions, AI quota and pending orders may be lost on restart or idle. **Use Free for a short supervised sandbox preview only**, not reliable transaction persistence. If an interrupted order disappears, inspect PayPal Sandbox activity and run the verifier with the original ID; never recreate it merely because local history vanished.

For reliable persistence, use a single paid Render instance with an attached persistent disk mounted at `/var/data` and set `DB_PATH=/var/data/agentpay.db`. Create the disk in Render settings (review current price before approving), keep ONE worker/instance, and back up SQLite using the SQLite backup API or stop the service before copying its DB files. Do not scale horizontally with SQLite. No paid services have been purchased. A managed PostgreSQL migration is a future improvement, not included.

## 4. State and reconciliation

- PROPOSED: snapshot of price, currency, budget and expected merchant; server-generated create and capture UUIDs.
- CREATING → AWAITING_APPROVAL: atomic SQLite reservation; use one stable create key. Verify order identity, reference, amount, currency and payee through PayPal GET before exposing sandbox approval URL.
- CREATE_REVIEW: if no order ID was received, the same proposal may replay the SAME create key within a conservative 30-minute window. If an order ID is known, reconcile instead. After window expiry review the merchant dashboard; do not blindly create another order.
- CAPTURING: atomic reservation; PayPal GET must confirm APPROVED before capture. A matching completed order is verified without a second capture call. After capture, GET again, and require one completed capture, same order/reference, expected merchant, amount and USD currency. Capture request ID is fixed.
- COMPLETED: verified capture ID stored locally. A repeated capture endpoint call returns the stored result rather than calling PayPal.
- REVIEW_REQUIRED: uncertain capture or mismatched data. Reconcile fetches order details using GET and only updates local status; it never calls capture. An unconfirmed prior capture isn't automatically retried, even if PayPal shows APPROVED.
- RECONCILING: short reserved verification operation. Stale in-flight states can be reconciled after two minutes. If the known order was never captured and PayPal verifies approval, resume via the authenticated history action.
- If PayPal shows an order as voided, pending, refunded, or otherwise not a single completed payment, manually check the merchant dashboard; this demo does not process refunds.

## 5. Security boundary

Single shared strong demo password (no individual account registration), per-browser random 8-hour HttpOnly sessions stored as hashes, secure cookies on HTTPS, SameSite=Lax for PayPal return, same-origin and CSRF checks on write endpoints, ten failed login attempts per global minute, no public payment/history endpoints, no raw payer information returned. The GET callback does not change transaction state; frontend POST requires its original authenticated session and CSRF token. Catalog prices, captured amounts and payees are determined server-side; LLM never decides what is charged. API endpoints and script use only PayPal sandbox.

A logout or expired session removes access to that browser's history. This prevents other demo guests from viewing it but is not a durable individual identity. Use the operator verifier for a prior order ID. Clearing cookies or switching browsers mid-checkout will likewise block capture. Rotating DEMO_PASSWORD doesn't immediately revoke existing browser sessions; delete sessions in the DB if revocation is needed. No webhooks, background reconciler, centralized per-user accounts, external rate limiter, or third-party security audit. Test this version in sandbox before sharing with judges. Use the same browser tab when returning from PayPal.

## 6. AI and $25 ceiling

Default: `ENABLE_AI=false`, no OpenAI calls, no paid APIs. The rules-based planner works offline from its catalog. Optional existing OpenAI API key: enable AI only on a supervised deployment, set AI_CALL_LIMIT (default 50, hard maximum 100 attempted calls per database) and use a dedicated project key and provider-side spend monitoring. Model fixed to gpt-4.1-mini, prompt input limited to 500 request characters and 3 catalog entries, output capped at 160 tokens. AI only produces explanatory text; failures fall back to deterministic rules.

The call limit is **not a guaranteed dollar cap**; a new/ephemeral database resets it, provider pricing changes, and provider-side budget controls may be advisory. If the $25 ceiling must be absolute, leave AI disabled until you have an enforceable account/key spend limit. This build spent $0 on API calls and hosting. Render Free limitations and any paid disk cost are separate from sandbox payment balances.

## 7. Tests

```bash
python -m unittest discover -s tests -v
node --check static/app.js
```

Tests use temporary databases, mock PayPal responses, and no live credentials. CI workflow runs Python tests on push/pull request. Covers auth, cross-session isolation, CSRF, throttling, budget policy, sandbox-only transport, stable request IDs, amount/currency/payee/reference mismatches, duplicate requests, interrupted capture recovery, approval checks, response headers and return safety. No live end-to-end sandbox checkout or actual Render deployment was performed for this update.

## References

- PayPal Orders v2: https://developer.paypal.com/docs/api/orders/v2/
- PayPal request IDs: https://developer.paypal.com/api/make-api-requests/
- Render FastAPI: https://render.com/docs/deploy-fastapi
- Render Free: https://render.com/docs/free
- Render disks: https://render.com/docs/disks
- Render environment variables: https://render.com/docs/environment-variables
