import os
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from pathlib import Path
import uuid
import httpx
from fastapi.testclient import TestClient

TEMP=tempfile.TemporaryDirectory()
os.environ.update(DB_PATH=str(Path(TEMP.name)/"test.db"), DEMO_PASSWORD="test-only-password-1234",
    PUBLIC_BASE_URL="http://localhost:8000", PAYPAL_BASE="https://api-m.sandbox.paypal.com",
    PAYPAL_MERCHANT_ID="DEMO123456789", PAYPAL_CLIENT_ID="mock-client",
    PAYPAL_CLIENT_SECRET="mock-secret", ENABLE_AI="false")
from app import main as m
ORIGIN={"Origin":m.PUBLIC}
ORDER="ORDER123"; CAP="CAPTURE123"

def details(pid,status="APPROVED",amount="12.00",currency="USD",merchant=m.MERCHANT,cap_amount="12.00",cap_currency="USD",cap_status="COMPLETED",order=ORDER,reference=None):
    unit={"reference_id":reference or pid,"amount":{"currency_code":currency,"value":amount},"payee":{"merchant_id":merchant}}
    if status=="COMPLETED":
        unit["payments"]={"captures":[{"id":CAP,"status":cap_status,"amount":{"currency_code":cap_currency,"value":cap_amount}}]}
    return {"id":order,"intent":"CAPTURE","status":status,"purchase_units":[unit],"links":[{"rel":"payer-action","href":"https://www.sandbox.paypal.com/checkoutnow?token="+ORDER}]}

class AppTests(unittest.TestCase):
    def setUp(self):
        with m.db() as c:
            for table in ("sessions","login_failures","proposals_v2"):
                c.execute("DELETE FROM "+table)
        self.c=TestClient(m.app,base_url=m.PUBLIC)
        response=self.c.post("/api/login",json={"password":m.PASSWORD},headers=ORIGIN)
        self.assertEqual(response.status_code,200)
        self.headers={**ORIGIN,"X-CSRF-Token":response.json()["csrf"]}
    def tearDown(self): self.c.close()
    def post(self,path,body,headers=None): return self.c.post(path,json=body,headers=headers or self.headers)
    def proposal(self):
        r=self.post("/api/analyze",{"query":"productivity tool","budget":"20"})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()["proposal_id"]
    def prepare(self,pid):
        with m.db() as c:
            c.execute("UPDATE proposals_v2 SET status='AWAITING_APPROVAL',paypal_order=?,approval_url=? WHERE id=?",(ORDER,"https://www.sandbox.paypal.com/checkoutnow?token="+ORDER,pid))
    def state(self,pid):
        with m.db() as c: return dict(c.execute("SELECT * FROM proposals_v2 WHERE id=?",(pid,)).fetchone())
    def mocks(self,side_effect):
        return patch.object(m,"paypal",new=AsyncMock(side_effect=side_effect))
    def test_unauthenticated_endpoints(self):
        anon=TestClient(m.app,base_url=m.PUBLIC)
        self.assertEqual(anon.get("/health").status_code,200)
        self.assertEqual(anon.get("/api/history").status_code,401)
        self.assertEqual(anon.get("/api/catalog").status_code,401)
        for route,body in [("analyze",{"query":"productivity","budget":10}),("checkout",{"proposal_id":str(uuid.uuid4())}),("capture",{"proposal_id":str(uuid.uuid4()),"token":ORDER}),("reconcile",{"proposal_id":str(uuid.uuid4())})]:
            self.assertEqual(anon.post("/api/"+route,json=body,headers=ORIGIN).status_code,401)
        anon.close()
    def test_login_cookie_and_logout(self):
        self.assertEqual(self.c.get("/api/session").status_code,200)
        self.assertEqual(self.post("/api/logout",{}).status_code,200)
        self.assertEqual(self.c.get("/api/history").status_code,401)
    def test_wrong_password_and_login_limit(self):
        anon=TestClient(m.app,base_url=m.PUBLIC)
        for _ in range(10): self.assertEqual(anon.post("/api/login",json={"password":"wrong"},headers=ORIGIN).status_code,401)
        self.assertEqual(anon.post("/api/login",json={"password":m.PASSWORD},headers=ORIGIN).status_code,429)
        anon.close()
    def test_csrf_and_origin(self):
        p={"query":"productivity","budget":20}
        self.assertEqual(self.post("/api/analyze",p,ORIGIN).status_code,403)
        self.assertEqual(self.post("/api/analyze",p,{**self.headers,"Origin":"https://other.example"}).status_code,403)
        self.assertEqual(self.c.post("/api/analyze",json=p,headers={"X-CSRF-Token":self.headers["X-CSRF-Token"]}).status_code,403)
    def test_session_isolation(self):
        pid=self.proposal(); other=TestClient(m.app,base_url=m.PUBLIC)
        h={**ORIGIN,"X-CSRF-Token":other.post("/api/login",json={"password":m.PASSWORD},headers=ORIGIN).json()["csrf"]}
        self.assertEqual(other.get("/api/history").json(),[])
        for route,payload in [("checkout",{}),("capture",{"token":ORDER}),("reconcile",{})]:
            self.assertEqual(other.post("/api/"+route,json={"proposal_id":pid,**payload},headers=h).status_code,404)
        self.assertEqual(len(self.c.get("/api/history").json()),1); other.close()
    def test_budget_and_category(self):
        self.assertIsNone(self.post("/api/analyze",{"query":"design template","budget":"15"}).json()["proposal_id"])
        self.assertIsNone(self.post("/api/analyze",{"query":"productivity","budget":"2"}).json()["proposal_id"])
        self.assertEqual(self.post("/api/analyze",{"query":"productivity","budget":"12"}).json()["selected"]["price"],"12.00")
        self.assertEqual(self.post("/api/analyze",{"query":"abc","budget":"-1"}).status_code,422)
    def test_create_and_reuse(self):
        pid=self.proposal()
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid,"CREATED"),details(pid,"CREATED")]) as pp:
            first=self.post("/api/checkout",{"proposal_id":pid})
            self.assertEqual(first.status_code,200,first.text)
            self.assertEqual(self.post("/api/checkout",{"proposal_id":pid}).json(),first.json())
            self.assertEqual(pp.await_count,2)
            post=pp.await_args_list[0].args
            self.assertEqual(post[2],"POST")
            self.assertEqual(post[4]["purchase_units"][0]["amount"]["value"],"12.00")
            self.assertEqual(post[4]["purchase_units"][0]["reference_id"],pid)
            self.assertEqual(post[5],self.state(pid)["create_key"])
            self.assertEqual(len(post[5]),36)
    def test_create_retry_same_idempotency_key(self):
        pid=self.proposal()
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([httpx.ReadTimeout("timeout"),details(pid,"CREATED"),details(pid,"CREATED")]) as pp:
            self.assertEqual(self.post("/api/checkout",{"proposal_id":pid}).status_code,502)
            self.assertEqual(self.state(pid)["status"],"CREATE_REVIEW")
            self.assertEqual(self.post("/api/checkout",{"proposal_id":pid}).status_code,200)
            self.assertEqual(pp.await_args_list[0].args[5],pp.await_args_list[1].args[5])
    def test_create_retry_expired(self):
        pid=self.proposal()
        with m.db() as c: c.execute("UPDATE proposals_v2 SET status='CREATE_REVIEW',first_create=? WHERE id=?",(m.now()-m.CREATE_WINDOW-1,pid))
        with self.mocks([]) as pp:
            self.assertEqual(self.post("/api/checkout",{"proposal_id":pid}).status_code,409)
            pp.assert_not_awaited()
    def test_create_rejects_external_approval_url(self):
        pid=self.proposal(); data=details(pid,"CREATED");data["links"][0]["href"]="https://evil.example/checkout"
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([data,details(pid,"CREATED")]):
            self.assertEqual(self.post("/api/checkout",{"proposal_id":pid}).status_code,502)
        self.assertEqual(self.state(pid)["paypal_order"],ORDER)
    def test_return_get_has_no_side_effects(self):
        pid=self.proposal(); self.prepare(pid)
        with self.mocks([]) as pp:
            response=self.c.get("/api/return",params={"proposal_id":pid,"token":ORDER},follow_redirects=False)
            self.assertEqual(response.status_code,303);pp.assert_not_awaited()
        self.assertEqual(self.state(pid)["status"],"AWAITING_APPROVAL")
    def test_capture_success_and_duplicate_ignored(self):
        pid=self.proposal();self.prepare(pid)
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid),{},details(pid,"COMPLETED")]) as pp:
            a=self.post("/api/capture",{"proposal_id":pid,"token":ORDER})
            self.assertEqual(a.status_code,200,a.text)
            self.assertEqual(a.json()["capture_id"],CAP)
            b=self.post("/api/capture",{"proposal_id":pid,"token":ORDER})
            self.assertEqual(b.json(),a.json())
            self.assertEqual([x.args[2] for x in pp.await_args_list],["GET","POST","GET"])
            self.assertEqual(pp.await_args_list[1].args[5],self.state(pid)["capture_key"])
    def test_wrong_token_does_not_call_paypal(self):
        pid=self.proposal();self.prepare(pid)
        with self.mocks([]) as pp:
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":"OTHER"}).status_code,409);pp.assert_not_awaited()
    def test_pre_capture_mismatches(self):
        for kwargs in ({"amount":"11.00"},{"currency":"EUR"},{"merchant":"OTHER12345678"},{"order":"WRONG"},{"reference":"bad"}):
            with self.subTest(kwargs=kwargs):
                with m.db() as c: c.execute("DELETE FROM proposals_v2")
                pid=self.proposal();self.prepare(pid)
                with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid,**kwargs)]) as pp:
                    self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,502)
                    self.assertEqual(pp.await_count,1)
                    self.assertEqual(self.state(pid)["status"],"REVIEW_REQUIRED")
    def test_post_capture_mismatches(self):
        for kwargs in ({"cap_amount":"11.00"},{"cap_currency":"EUR"},{"cap_status":"PENDING"},{"merchant":"OTHER12345678"}):
            with self.subTest(kwargs=kwargs):
                with m.db() as c: c.execute("DELETE FROM proposals_v2")
                pid=self.proposal();self.prepare(pid)
                with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid),{},details(pid,"COMPLETED",**kwargs)]):
                    self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,502)
                    self.assertIsNone(self.state(pid)["capture_id"])
    def test_unapproved_no_charge_can_continue(self):
        pid=self.proposal();self.prepare(pid)
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid,"CREATED")]) as pp:
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,409)
            self.assertEqual(pp.await_count,1)
        self.assertIsNone(self.state(pid)["capture_started"])
        self.assertEqual(self.state(pid)["status"],"AWAITING_APPROVAL")
    def test_lost_capture_response_reconcile_get_only(self):
        pid=self.proposal();self.prepare(pid)
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid),httpx.ReadTimeout("timeout"),details(pid,"COMPLETED")]) as pp:
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,502)
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,409)
            r=self.post("/api/reconcile",{"proposal_id":pid})
            self.assertEqual(r.json()["capture_id"],CAP)
            self.assertEqual([x.args[2] for x in pp.await_args_list],["GET","POST","GET"])
    def test_reconcile_approved_after_uncertain_capture_does_not_retry(self):
        pid=self.proposal();self.prepare(pid)
        with m.db() as c: c.execute("UPDATE proposals_v2 SET status='REVIEW_REQUIRED',capture_started=? WHERE id=?",(m.now(),pid))
        with patch.object(m,"paypal_token",new=AsyncMock(return_value="access")),self.mocks([details(pid)]) as pp:
            self.assertEqual(self.post("/api/reconcile",{"proposal_id":pid}).json()["status"],"REVIEW_REQUIRED")
            self.assertEqual(pp.await_args.args[2],"GET")
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,409)
    def test_concurrent_state_prevents_second_capture(self):
        pid=self.proposal();self.prepare(pid)
        with m.db() as c: c.execute("UPDATE proposals_v2 SET status='CAPTURING',updated=? WHERE id=?",(m.now(),pid))
        with self.mocks([]) as pp:
            self.assertEqual(self.post("/api/capture",{"proposal_id":pid,"token":ORDER}).status_code,409)
            self.assertEqual(self.post("/api/reconcile",{"proposal_id":pid}).status_code,409)
            pp.assert_not_awaited()
    def test_headers_and_secrets(self):
        r=self.c.get("/")
        self.assertIn("script-src 'self'",r.headers["content-security-policy"])
        self.assertEqual(r.headers["cache-control"],"no-store")
        self.assertNotIn("mock-secret",r.text)
        self.assertEqual(self.c.get("/docs").status_code,404)
    def test_paypal_transport_sandbox_and_key(self):
        import asyncio
        def handler(request):
            self.assertEqual(request.url.host,"api-m.sandbox.paypal.com")
            self.assertEqual(request.headers["PayPal-Request-Id"],"unique-key")
            return httpx.Response(201,json={"id":ORDER})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await m.paypal(client,"access","POST","/v2/checkout/orders",{},"unique-key")
        self.assertEqual(asyncio.run(run())["id"],ORDER)

if __name__=="__main__": unittest.main()
