"""End-to-end HTTP stress simulator. Starts moving riders and delivers orders.

Run against an isolated deployment with ENABLE_EVAL_HOOKS=true and the matching
PAYMENT_WEBHOOK_SECRET in your environment. No secret is committed.
"""
import argparse,asyncio,hashlib,hmac,json,math,os,random,statistics,time,uuid
from collections import Counter
import httpx

def auth(a): return {"Authorization":"Bearer "+a["token"]}
def signature(raw,secret):
    t=str(int(time.time()))
    return f"t={t},v1="+hmac.new(secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
def checked(res):
    if not res.is_success: raise RuntimeError(f"{res.status_code} {res.request.method} {res.request.url.path}: {res.text[:300]}")
    return res.json()

async def simulate(args):
    secret=os.environ.get("PAYMENT_WEBHOOK_SECRET")
    if not secret: raise SystemExit("Set PAYMENT_WEBHOOK_SECRET to match server")
    start=time.monotonic()
    lat,lng=29.8543,77.888
    async with httpx.AsyncClient(base_url=args.url,trust_env=False,timeout=20,limits=httpx.Limits(max_connections=80,max_keepalive_connections=40)) as client:
        batch=checked(await client.post("/api/eval/actors",json={"riders":args.riders,"restaurants":8,"customers":max(10,min(args.orders,100)),"near":{"lat":lat,"lng":lng},"rider_capacity":2}))
        riders=batch["riders"]; customers=batch["customers"]; restaurants=batch["restaurants"]
        expected=set(); assigned={}; completed=set(); latencies=[]; loads=Counter(); max_load=Counter(); errors=[]
        seen_offers=set(); stop=asyncio.Event(); sem=asyncio.Semaphore(30)
        async def call(method,path,**kw):
            async with sem: return await client.request(method,path,**kw)
        async def set_status(a,oid,status):
            return checked(await call("POST",f"/api/orders/{oid}/status",headers=auth(a),json={"status":status}))
        async def create_order(i):
            c=customers[i%len(customers)]; r=restaurants[i%len(restaurants)]
            body={"restaurant_id":r["id"],"total":125,"pickup":{"lat":lat+random.uniform(-.008,.008),"lng":lng+random.uniform(-.008,.008)},"dropoff":{"lat":lat+random.uniform(-.015,.015),"lng":lng+random.uniform(-.015,.015)}}
            o=checked(await call("POST","/api/orders",headers={**auth(c),"Idempotency-Key":uuid.uuid4().hex},json=body))
            oid=o["id"]; expected.add(oid)
            raw=json.dumps({"id":uuid.uuid4().hex,"type":"payment.succeeded","data":{"order_id":oid,"amount":o["total"]}},separators=(",",":")).encode()
            checked(await call("POST","/api/payments/webhook",content=raw,headers={"Content-Type":"application/json","X-Signature":signature(raw,secret)}))
            await set_status(r,oid,"ACCEPTED")
            await set_status(r,oid,"READY")
        async def move(r,i):
            while not stop.is_set():
                phase=time.monotonic()*.13+i
                checked(await call("POST",f"/api/riders/{r['id']}/location",headers=auth(r),json={"lat":lat+.012*math.sin(phase),"lng":lng+.012*math.cos(phase)}))
                try: await asyncio.wait_for(stop.wait(),5)
                except asyncio.TimeoutError: pass
        async def deliver(r,offer):
            rid=r["id"]; oid=offer["order_id"]; fid=offer["offer_id"]
            if fid in seen_offers: return
            seen_offers.add(fid)
            # Deliberately race duplicate accept requests; both can return idempotent success.
            res=await asyncio.gather(*[call("POST",f"/api/riders/{rid}/offers/{fid}/accept",headers=auth(r)) for _ in range(2)])
            valid=[x for x in res if x.is_success]
            if not valid:
                if all(x.status_code in (404,409) for x in res): return
                checked(res[0])
            data=valid[0].json()
            if oid in assigned and assigned[oid]!=rid: raise AssertionError("DOUBLE ASSIGNMENT")
            if oid in assigned: return
            assigned[oid]=rid
            loads[rid]+=1; max_load[rid]=max(max_load[rid],loads[rid])
            assert loads[rid]<=r["capacity"],"CAPACITY BREACH"
            latencies.append(data["assigned_at"]-data["ready_at"])
            await set_status(r,oid,"PICKED_UP")
            await asyncio.sleep(.3)
            await set_status(r,oid,"DELIVERED")
            loads[rid]-=1; completed.add(oid)
        async def poll(r):
            while not stop.is_set():
                res=checked(await call("GET",f"/api/riders/{r['id']}/offers",headers=auth(r)))
                await asyncio.gather(*(deliver(r,o) for o in res["offers"]))
                try: await asyncio.wait_for(stop.wait(),.7)
                except asyncio.TimeoutError: pass
        async def guarded(fn,*a):
            try: await fn(*a)
            except Exception as e: errors.append(str(e)); stop.set()
        tasks=[asyncio.create_task(guarded(move,r,i)) for i,r in enumerate(riders)]
        tasks += [asyncio.create_task(guarded(poll,r)) for r in riders]
        try:
            # Bounded batches prevent create requests starving acceptance and pings.
            for i in range(0,args.orders,30):
                await asyncio.gather(*(create_order(j) for j in range(i,min(i+30,args.orders))))
                if errors: break
            deadline=start+args.deadline
            while len(completed)<args.orders and not errors and time.monotonic()<deadline:
                await asyncio.sleep(.2)
        finally:
            stop.set()
            await asyncio.gather(*tasks,return_exceptions=True)
        latency=sorted(latencies)
        report={"orders_requested":args.orders,"orders_created":len(expected),"riders":args.riders,"assigned":len(assigned),"delivered":len(completed),"elapsed_seconds":round(time.monotonic()-start,2),"mean_assignment_seconds":round(statistics.mean(latency),3) if latency else None,"p95_assignment_seconds":round(latency[max(0,math.ceil(.95*len(latency))-1)],3) if latency else None,"max_observed_rider_load":max(max_load.values(),default=0),"duplicate_assignment_violations":int(any("DOUBLE ASSIGNMENT" in e for e in errors)),"capacity_violations":int(any("CAPACITY BREACH" in e for e in errors)),"errors":errors}
        print(json.dumps(report,indent=2))
        if args.report:
            with open(args.report,"w",encoding="utf-8") as f: json.dump(report,f,indent=2)
        assert time.monotonic()<=deadline and len(completed)==args.orders and not errors,"Simulation did not complete"
if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--url",default="http://127.0.0.1:8000")
    p.add_argument("--orders",type=int,default=200)
    p.add_argument("--riders",type=int,default=100)
    p.add_argument("--deadline",type=float,default=120)
    p.add_argument("--report")
    asyncio.run(simulate(p.parse_args()))


