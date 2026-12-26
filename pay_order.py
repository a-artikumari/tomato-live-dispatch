"""Mock payment provider. Sign exact bytes using env secret."""
import argparse,hashlib,hmac,json,os,time,uuid,httpx
p=argparse.ArgumentParser()
p.add_argument("order_id");p.add_argument("amount",type=float)
p.add_argument("--url",default="http://127.0.0.1:8000")
p.add_argument("--event-id",default=None)
args=p.parse_args()
secret=os.environ.get("PAYMENT_WEBHOOK_SECRET")
if not secret: raise SystemExit("Set PAYMENT_WEBHOOK_SECRET in the shell")
raw=json.dumps({"id":args.event_id or uuid.uuid4().hex,"type":"payment.succeeded","data":{"order_id":args.order_id,"amount":args.amount}},separators=(",",":")).encode()
t=str(int(time.time()))
sig="t="+t+",v1="+hmac.new(secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
with httpx.Client(trust_env=False,timeout=15) as c:
    r=c.post(args.url+"/api/payments/webhook",content=raw,headers={"Content-Type":"application/json","X-Signature":sig})
    print(r.status_code,r.text);r.raise_for_status()

