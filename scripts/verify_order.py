"""Read-only sandbox payment verification, including legacy MVP orders."""
import argparse
import os
import re
import sys
from decimal import Decimal, InvalidOperation
import httpx
from dotenv import load_dotenv

SANDBOX="https://api-m.sandbox.paypal.com"
def main():
    load_dotenv()
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("order_id")
    ap.add_argument("--amount",required=True,help="Expected USD amount, e.g. 12.00")
    ap.add_argument("--reference",help="Optional expected proposal UUID")
    a=ap.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",a.order_id): ap.error("Invalid order ID")
    merchant=os.getenv("PAYPAL_MERCHANT_ID","")
    client_id=os.getenv("PAYPAL_CLIENT_ID","")
    secret=os.getenv("PAYPAL_CLIENT_SECRET","")
    if not re.fullmatch(r"[A-Z0-9]{13}",merchant) or not client_id or not secret:
        ap.error("Configure sandbox merchant ID, client ID and secret in .env")
    try:
        amount=Decimal(a.amount)
        if not amount.is_finite() or amount<=0: raise ValueError()
        with httpx.Client(timeout=20,trust_env=False) as client:
            r=client.post(SANDBOX+"/v1/oauth2/token",auth=(client_id,secret),data={"grant_type":"client_credentials"})
            r.raise_for_status()
            token=r.json()["access_token"]
            r=client.get(SANDBOX+"/v2/checkout/orders/"+a.order_id,headers={"Authorization":"Bearer "+token})
            r.raise_for_status()
            order=r.json()
        units=order.get("purchase_units",[])
        if len(units)!=1: raise ValueError("Unexpected purchase units")
        unit=units[0]; captures=unit.get("payments",{}).get("captures",[])
        def money(obj):
            return obj.get("currency_code")=="USD" and Decimal(obj.get("value","NaN"))==amount
        passed=(order.get("id")==a.order_id and order.get("intent")=="CAPTURE" and order.get("status")=="COMPLETED"
            and unit.get("payee",{}).get("merchant_id")==merchant and money(unit.get("amount",{}))
            and (not a.reference or unit.get("reference_id")==a.reference)
            and len(captures)==1 and captures[0].get("status")=="COMPLETED"
            and money(captures[0].get("amount",{})) and bool(captures[0].get("id")))
        print("VERIFIED" if passed else "NOT VERIFIED")
        print("Order:",a.order_id,"Status:",order.get("status"))
        if captures: print("Capture:",captures[0].get("id"),"Status:",captures[0].get("status"))
        print("Expected USD amount and merchant matched:",passed)
        return 0 if passed else 1
    except (ValueError,InvalidOperation,KeyError,TypeError,httpx.HTTPError):
        print("Verification failed. Check credentials and sandbox merchant activity.",file=sys.stderr)
        return 1
if __name__=="__main__": sys.exit(main())
