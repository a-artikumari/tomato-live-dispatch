"""Checks real HTTP SSE updates with a moving rider, not just final snapshots."""
import asyncio,hashlib,hmac,json,os,time,uuid,argparse
import httpx
def auth(a): return {"Authorization":"Bearer "+a["token"]}
def check(r):
    r.raise_for_status(); return r.json()
async def main(url):
    secret=os.environ["PAYMENT_WEBHOOK_SECRET"]
    async with httpx.AsyncClient(base_url=url,trust_env=False,timeout=10) as c:
        # An isolated far-away city point avoids previous simulator riders.
        near={"lat":20.1,"lng":78.2}
        batch=check(await c.post("/api/eval/actors",json={"riders":1,"restaurants":1,"customers":1,"near":near,"rider_capacity":1}))
        r=batch["riders"][0]; restaurant=batch["restaurants"][0]; customer=batch["customers"][0]
        async def ping(lat,lng):
            return check(await c.post(f"/api/riders/{r['id']}/location",headers=auth(r),json={"lat":lat,"lng":lng}))
        await ping(20.1,78.2)
        o=check(await c.post("/api/orders",headers={**auth(customer),"Idempotency-Key":uuid.uuid4().hex},json={"restaurant_id":restaurant["id"],"total":42,"pickup":near,"dropoff":{"lat":20.11,"lng":78.21}}))
        oid=o["id"]
        raw=json.dumps({"id":uuid.uuid4().hex,"type":"payment.succeeded","data":{"order_id":oid,"amount":42}},separators=(",",":")).encode(); t=str(int(time.time()))
        sig="t="+t+",v1="+hmac.new(secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
        check(await c.post("/api/payments/webhook",content=raw,headers={"X-Signature":sig}))
        async def status(a,s):
            return check(await c.post(f"/api/orders/{oid}/status",headers=auth(a),json={"status":s}))
        await status(restaurant,"ACCEPTED");await status(restaurant,"READY")
        for _ in range(50):
            offers=check(await c.get(f"/api/riders/{r['id']}/offers",headers=auth(r)))["offers"]
            if offers: break
            await asyncio.sleep(.1)
        assert offers,"No offer"
        check(await c.post(f"/api/riders/{r['id']}/offers/{offers[0]['offer_id']}/accept",headers=auth(r)))
        await status(r,"PICKED_UP")
        updates=[]
        async def stream():
            async with c.stream("GET",f"/api/orders/{oid}/track",headers=auth(customer)) as res:
                assert res.status_code==200 and "text/event-stream" in res.headers["content-type"]
                async for line in res.aiter_lines():
                    if line.startswith("data: "):
                        data=json.loads(line[6:]); updates.append(data)
                        if data["status"]=="DELIVERED": break
        task=asyncio.create_task(stream())
        for _ in range(25):
            if updates: break
            await asyncio.sleep(.1)
        assert updates,"No initial event"
        initial=updates[0]["eta_seconds"]
        await ping(20.109,78.209)
        for _ in range(50):
            if len(updates)>1 and updates[-1]["rider_location"]["lat"]==20.109: break
            await asyncio.sleep(.1)
        assert updates[-1]["rider_location"]["lat"]==20.109,"No location event"
        assert updates[-1]["eta_seconds"]<initial,"ETA did not decrease"
        lower=updates[-1]["eta_seconds"]
        await status(r,"DELIVERED"); await asyncio.wait_for(task,5)
        assert updates[-1]["status"]=="DELIVERED"
        print(json.dumps({"events_received":len(updates),"initial_eta_seconds":initial,"updated_eta_seconds":lower,"final_status":updates[-1]["status"]},indent=2))
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--url",default="http://127.0.0.1:8000")
    asyncio.run(main(p.parse_args().url))

