"""HTTP API, realtime gateway, and lifecycle."""
import asyncio,hashlib,hmac,json,logging,random,sqlite3,threading,time
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI,Depends,Header,Request
from fastapi.responses import JSONResponse,StreamingResponse,HTMLResponse,PlainTextResponse
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPBearer,HTTPAuthorizationCredentials
from starlette.exceptions import HTTPException
from pydantic import ValidationError
from .config import Settings
from .recovery import Recovery
from .store import Store,uid,event,enqueue,active_load,put_location
from .schemas import ActorBatch,Coordinates,OrderCreate,StatusChange,PaymentEvent,Ask,Login
from .security import token_for,verify_token,role,self_rider,password_hash,password_matches
from .domain import ApiError,fail,get_order,authorize_order,projection,classify_delay
from .dispatch import DispatchWorker
from .support import answer_support
log=logging.getLogger("tomato")
bearer=HTTPBearer(auto_error=False)
def err(status,code,message,details=None):
    content={"error":{"code":code,"message":message}}
    if details is not None: content["error"]["details"]=details
    return JSONResponse(content,status_code=status)
def canonical(v): return json.dumps(v,sort_keys=True,separators=(",",":"),ensure_ascii=False)

def create_app(settings=None):
    cfg=settings or Settings()
    store=Store(cfg.db_path)
    recovery=Recovery(store,cfg.jwt_secret)
    @asynccontextmanager
    async def lifespan(app):
        recovery.start()
        store.initialize()
        if cfg.demo_password:
            ph=password_hash(cfg.demo_password)
            with store.write() as db:
                for r in ("customer","restaurant","rider","admin"):
                    db.execute("INSERT OR IGNORE INTO actors(id,role,capacity,lat,lng,password_hash) VALUES(?,?,?,?,?,?)",("demo-"+r,r,2 if r=="rider" else 0,29.8543,77.888,ph))
        worker=DispatchWorker(store,cfg); worker.start()
        try: yield
        finally:
            worker.stop()
            recovery.close()
    app=FastAPI(title="Tomato Live",version="1.0.0",description="Authenticated delivery lifecycle, durable dispatch queue, signed payments, location and SSE tracking.",lifespan=lifespan)
    app.state.store,app.state.settings=store,cfg
    @app.exception_handler(ApiError)
    async def api_error(request,exc): return err(exc.status,exc.code,exc.message)
    @app.exception_handler(RequestValidationError)
    async def validation_error(request,exc): return err(422,"VALIDATION_ERROR","Invalid request",[{"field":".".join(map(str,e["loc"])),"message":e["msg"]} for e in exc.errors()])
    @app.exception_handler(HTTPException)
    async def http_error(request,exc): return err(exc.status_code,"HTTP_ERROR",str(exc.detail))
    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(request,exc):
        log.exception("Database operation failed")
        return err(503,"STORE_UNAVAILABLE","Storage temporarily unavailable; retry")
    @app.exception_handler(Exception)
    async def unhandled(request,exc):
        log.exception("Unexpected API error")
        return err(500,"INTERNAL_ERROR","Unexpected server error")

    limits={}; lock=threading.Lock()
    @app.middleware("http")
    async def rate_limit(request,call_next):
        if cfg.rate_limit and request.url.path.startswith("/api/"):
            t=request.headers.get("authorization","")
            anonymous=request.url.path in ("/api/demo","/api/eval/actors","/api/payments/webhook","/api/auth/login")
            key=hashlib.sha256(t.encode()).hexdigest() if t and not anonymous else (request.client.host if request.client else "unknown")
            is_ping=request.url.path.endswith("/location")
            path=request.url.path
            if anonymous or not t: key=request.client.host if request.client else "unknown"
            else:
                try: key=verify_token(t.split(" ",1)[-1],cfg)["sub"]
                except ApiError: key=request.client.host if request.client else "unknown"
            scope="ping" if is_ping else path if path in ("/api/auth/login","/api/support/ask","/api/eval/actors","/api/demo") else "general"
            bucket=(key,scope)
            maximum,rate={"ping":(20,2),"/api/demo":(3,.05),"/api/auth/login":(8,.25),"/api/support/ask":(15,1),"/api/eval/actors":(60,2)}.get(scope,(1500,50))
            now=time.monotonic()
            with lock:
                if len(limits)>10000:
                    for k,(_,at) in list(limits.items()):
                        if now-at>600: limits.pop(k,None)
                    if len(limits)>20000: limits.clear()
                available,last=limits.get(bucket,(maximum,now))
                available=min(maximum,available+(now-last)*rate)
                if available<1:
                    response=err(429,"RATE_LIMITED","Too many requests; retry shortly")
                    response.headers["Retry-After"]=str(max(1,int(1/rate))); return response
                limits[bucket]=(available-1,now)
        return await call_next(request)

    @app.middleware('http')
    async def request_trace(request,call_next):
        rid=uid()
        started=time.monotonic()
        response=await call_next(request)
        response.headers['X-Request-ID']=rid
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='no-referrer'
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control']='no-store'
        route=getattr(request.scope.get('route'),'path','unmatched')
        logging.getLogger('uvicorn.error').info(canonical(dict(request_id=rid,route=route,
            method=request.method,status=response.status_code,headers_ms=round((time.monotonic()-started)*1000,2))))
        return response

    def actor(credentials:HTTPAuthorizationCredentials=Depends(bearer)):
        if not credentials: fail(401,"AUTH_REQUIRED","Bearer token required")
        claims=verify_token(credentials.credentials,cfg)
        with store.read() as db: row=db.execute("SELECT * FROM actors WHERE id=?",(claims["sub"],)).fetchone()
        if not row or row["role"]!=claims["role"]: fail(401,"INVALID_TOKEN","Actor no longer exists")
        return dict(row)

    @app.get("/",response_class=HTMLResponse,include_in_schema=False)
    def home(): return Path(__file__).with_name("index.html").read_text(encoding="utf-8-sig")
    @app.get("/health")
    def health():
        with store.read() as db: db.execute("SELECT 1").fetchone()
        return {"status":"ok","service":"tomato-live","dispatch":"durable-queue","eval_enabled":cfg.eval_enabled,
                "recovery":recovery.state,"restored":recovery.restored,"checkpoint_at":recovery.saved}

    def public_stats():
        # Bounded aggregate only. Never publish coordinates, actor or order IDs.
        now=time.time()
        with store.read() as db:
            db.execute('BEGIN')
            online=db.execute('SELECT count(*) FROM locations WHERE seen>?',(now-cfg.offline_after,)).fetchone()[0]
            waiting=db.execute('SELECT count(*) FROM dispatch_jobs').fetchone()[0]
            samples=sorted(max(0,r[0]) for r in db.execute('''SELECT assigned_at-ready_at FROM orders
                WHERE assigned_at IS NOT NULL AND ready_at IS NOT NULL ORDER BY assigned_at DESC LIMIT 100'''))
            policy=[r[0] for r in db.execute("SELECT detail FROM order_events WHERE type='dispatch_policy' ORDER BY seq DESC LIMIT 100")]
        return dict(online_riders=online,queued_orders=waiting,assignments_sampled=len(samples),
            p95_seconds=round(samples[(95*len(samples)-1)//100],3) if samples else None,
            batch_offers=sum(x.endswith(':batch') for x in policy),
            surge_offers=sum(x.startswith('surge:') for x in policy),offers_sampled=len(policy))

    @app.get('/api/operations')
    def operations():
        return public_stats()

    @app.get('/metrics',response_class=PlainTextResponse)
    def prometheus():
        return ''.join(f'# TYPE tomato_{k} gauge\ntomato_{k} {v}\n'
                       for k,v in public_stats().items() if v is not None)

    @app.post("/api/auth/login")
    def login(body:Login):
        with store.read() as db: a=db.execute("SELECT * FROM actors WHERE id=?",(body.id,)).fetchone()
        if not a or not password_matches(body.password,a["password_hash"]): fail(401,"INVALID_CREDENTIALS","Invalid login")
        return {"id":a["id"],"role":a["role"],"token":token_for(a,cfg)}

    @app.post("/api/eval/actors")
    def eval_actors(body:ActorBatch):
        if not cfg.eval_enabled: fail(404,"NOT_FOUND","Evaluation hooks disabled")
        result={"riders":[],"restaurants":[],"customers":[]}
        with store.write() as db:
            now=time.time()
            for plural,r,n in (("riders","rider",body.riders),("restaurants","restaurant",body.restaurants),("customers","customer",body.customers)):
                for _ in range(n):
                    a={"id":uid(),"role":r,"capacity":body.rider_capacity if r=="rider" else 0}
                    lat=max(-90,min(90,body.near.lat+(random.random()-.5)*.004))
                    lng=max(-180,min(180,body.near.lng+(random.random()-.5)*.004))
                    db.execute("INSERT INTO actors(id,role,capacity,lat,lng) VALUES(?,?,?,?,?)",(a["id"],r,a["capacity"],lat,lng))
                    if r=="rider": put_location(db,a["id"],lat,lng,now)
                    result[plural].append({"id":a["id"],"token":token_for(a,cfg),**({"capacity":a["capacity"]} if r=="rider" else {})})
        return result

    @app.post("/api/orders",status_code=201)
    def create_order(body:OrderCreate,identity=Depends(actor),key:str|None=Header(default=None,alias="Idempotency-Key")):
        role(identity,"customer","admin")
        if not key or not key.strip() or len(key)>200: fail(400,"IDEMPOTENCY_KEY_REQUIRED","Idempotency-Key must contain 1–200 characters")
        cid=body.customer_id or identity["id"]
        if identity["role"]=="customer" and cid!=identity["id"]: fail(403,"FORBIDDEN","Cannot create order as another customer")
        payload=body.model_dump(mode="json"); payload["customer_id"]=cid
        digest=hashlib.sha256(canonical(payload).encode()).hexdigest()
        with store.write() as db:
            old=db.execute("SELECT * FROM idempotency WHERE customer_id=? AND key=?",(cid,key)).fetchone()
            if old:
                if old["fingerprint"]!=digest: fail(409,"IDEMPOTENCY_CONFLICT","Key already used for different order")
                return JSONResponse(projection(db,get_order(db,old["order_id"]),cfg),status_code=200,headers={"Idempotency-Replayed":"true"})
            restaurant=db.execute("SELECT * FROM actors WHERE id=? AND role='restaurant'",(body.restaurant_id,)).fetchone()
            customer=db.execute("SELECT * FROM actors WHERE id=? AND role='customer'",(cid,)).fetchone()
            if not restaurant or not customer: fail(422,"INVALID_ACTOR","Valid restaurant and customer required")
            pickup=body.pickup or Coordinates(lat=restaurant["lat"],lng=restaurant["lng"])
            drop=body.dropoff or Coordinates(lat=customer["lat"],lng=customer["lng"])
            now=time.time(); oid=uid()
            db.execute("""INSERT INTO orders(id,customer_id,restaurant_id,status,total_cents,pickup_lat,pickup_lng,dropoff_lat,dropoff_lng,items,created,updated) VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?,?)""",(oid,cid,body.restaurant_id,int(body.total*100),pickup.lat,pickup.lng,drop.lat,drop.lng,canonical(payload["items"]),now,now))
            db.execute("INSERT INTO idempotency VALUES(?,?,?,?)",(cid,key,digest,oid))
            event(db,oid,"status","PLACED",now)
            return projection(db,get_order(db,oid),cfg)

    @app.get("/api/orders/{order_id}")
    def order_detail(order_id:str,identity=Depends(actor)):
        with store.read() as db:
            db.execute("BEGIN")
            o=get_order(db,order_id); authorize_order(o,identity)
            return projection(db,o,cfg)

    @app.post("/api/orders/{order_id}/status")
    def change_status(order_id:str,body:StatusChange,identity=Depends(actor)):
        with store.write() as db:
            o=get_order(db,order_id); authorize_order(o,identity)
            old,new=o["status"],body.status; r=identity["role"]
            if new in ("ACCEPTED","READY"): role(identity,"restaurant","admin")
            elif new in ("PICKED_UP","DELIVERED"): role(identity,"rider","admin")
            elif new=="CANCELLED": role(identity,"customer","restaurant","admin")
            else: fail(409,"ILLEGAL_TRANSITION","Cannot reset order to PLACED")
            if old==new: return projection(db,o,cfg)
            transitions={"PLACED":{"ACCEPTED","CANCELLED"},"ACCEPTED":{"READY","CANCELLED"},"READY":{"PICKED_UP","CANCELLED"},"PICKED_UP":{"DELIVERED"},"DELIVERED":set(),"CANCELLED":set()}
            if new not in transitions[old]: fail(409,"ILLEGAL_TRANSITION",f"Cannot transition from {old} to {new}")
            if new=="CANCELLED" and old=="READY" and (r!="admin" or o["rider_id"]): fail(409,"CANCELLATION_NOT_ALLOWED","Only admin may cancel unassigned READY order")
            if new=="ACCEPTED" and not o["paid"]: fail(409,"PAYMENT_REQUIRED","Payment must succeed before acceptance")
            if new in ("PICKED_UP","DELIVERED") and not o["rider_id"]: fail(409,"RIDER_REQUIRED","An assigned rider required")
            now=time.time()
            db.execute("UPDATE orders SET status=?,updated=? WHERE id=?",(new,now,order_id))
            if new=="READY":
                db.execute("UPDATE orders SET ready_at=? WHERE id=?",(now,order_id)); enqueue(db,order_id,now)
            if new=="PICKED_UP": db.execute("UPDATE orders SET picked_up_at=? WHERE id=?",(now,order_id))
            if new=="DELIVERED": db.execute("UPDATE orders SET delivered_at=? WHERE id=?",(now,order_id))
            if new=="CANCELLED":
                db.execute("UPDATE offers SET state='CANCELLED' WHERE order_id=? AND state='PENDING'",(order_id,))
                db.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(order_id,))
            event(db,order_id,"status",new,now)
            return projection(db,get_order(db,order_id),cfg)

    @app.post("/api/riders/{rider_id}/location")
    def location(rider_id:str,body:Coordinates,identity=Depends(actor)):
        self_rider(identity,rider_id)
        with store.write() as db:
            if not db.execute("SELECT 1 FROM actors WHERE id=? AND role='rider'",(rider_id,)).fetchone(): fail(404,"RIDER_NOT_FOUND","Rider not found")
            now=time.time(); put_location(db,rider_id,body.lat,body.lng,now)
        return {"id":rider_id,"lat":body.lat,"lng":body.lng,"online":True,"timestamp":now}

    @app.get("/api/riders/{rider_id}/route")
    def route(rider_id:str,identity=Depends(actor)):
        from .domain import route_plan
        self_rider(identity,rider_id)
        with store.read() as db:
            db.execute("BEGIN")
            row=db.execute("SELECT * FROM locations WHERE rider_id=? AND seen>?",(rider_id,time.time()-cfg.offline_after)).fetchone()
            if not row: fail(409,"RIDER_OFFLINE","Send a location ping first")
            stops=route_plan(db,row,row["lat"],row["lng"])
            return {"stops":stops,"orders":len({s["order_id"] for s in stops})}

    @app.get("/api/riders/{rider_id}/offers")
    def rider_offers(rider_id:str,identity=Depends(actor)):
        self_rider(identity,rider_id)
        with store.read() as db:
            now=time.time()
            rows=db.execute("""SELECT o.id AS offer_id,o.order_id,o.expires AS expires_at FROM offers o JOIN locations l ON l.rider_id=o.rider_id WHERE o.rider_id=? AND o.state='PENDING' AND o.expires>? AND l.seen>? ORDER BY o.created""",(rider_id,now,now-cfg.offline_after))
            return {"offers":[dict(row) for row in rows]}

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
    def accept_offer(rider_id:str,offer_id:str,identity=Depends(actor)):
        self_rider(identity,rider_id)
        with store.write() as db:
            now=time.time()
            offer=db.execute("SELECT * FROM offers WHERE id=? AND rider_id=?",(offer_id,rider_id)).fetchone()
            if not offer: fail(404,"OFFER_NOT_FOUND","Offer not found for this rider")
            o=get_order(db,offer["order_id"])
            if offer["state"]=="ACCEPTED" and o["rider_id"]==rider_id:
                return {"offer_id":offer_id,**projection(db,o,cfg)}
            if offer["state"]!="PENDING" or offer["expires"]<=now: fail(409,"OFFER_EXPIRED","Offer no longer available")
            if o["status"]!="READY" or o["rider_id"]: fail(409,"ORDER_UNAVAILABLE","Order cannot be assigned")
            loc=db.execute("SELECT l.seen,a.capacity FROM locations l JOIN actors a ON a.id=l.rider_id WHERE rider_id=?",(rider_id,)).fetchone()
            if not loc or loc["seen"]<=now-cfg.offline_after: fail(409,"RIDER_OFFLINE","Send location ping first")
            if active_load(db,rider_id,now)>loc["capacity"]: fail(409,"CAPACITY_EXCEEDED","Rider capacity reached")
            changed=db.execute("UPDATE orders SET rider_id=?,assigned_at=?,updated=? WHERE id=? AND status='READY' AND rider_id IS NULL",(rider_id,now,now,o["id"])).rowcount
            if changed!=1: fail(409,"ORDER_UNAVAILABLE","Order already assigned")
            db.execute("UPDATE offers SET state='ACCEPTED' WHERE id=?",(offer_id,))
            db.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(o["id"],))
            event(db,o["id"],"rider_assigned",rider_id,now)
            return {"offer_id":offer_id,**projection(db,get_order(db,o["id"]),cfg)}

    @app.post("/api/payments/webhook",openapi_extra={"requestBody":{"required":True,"content":{"application/json":{"schema":{"type":"object","required":["id","type","data"],"properties":{"id":{"type":"string"},"type":{"type":"string","enum":["payment.succeeded"]},"data":{"type":"object","required":["order_id","amount"],"properties":{"order_id":{"type":"string"},"amount":{"type":"number"}}}}}}}}})
    async def payment(request:Request,signature:str|None=Header(default=None,alias="X-Signature")):
        chunks=[]; size=0
        async for chunk in request.stream():
            size+=len(chunk)
            if size>65536: fail(413,"PAYLOAD_TOO_LARGE","Webhook too large")
            chunks.append(chunk)
        raw=b"".join(chunks)
        if not cfg.webhook_secret: fail(503,"PAYMENT_NOT_CONFIGURED","Webhook secret not configured")
        try:
            parts=dict(piece.split("=",1) for piece in (signature or "").split(","))
            stamp=parts["t"]; ts=int(stamp); given=parts["v1"]
            if abs(time.time()-ts)>300: raise ValueError("stale")
            expected=hmac.new(cfg.webhook_secret.encode(),stamp.encode()+b"."+raw,hashlib.sha256).hexdigest()
            if not hmac.compare_digest(given,expected): raise ValueError("signature")
        except (ValueError,KeyError,TypeError): fail(401,"INVALID_SIGNATURE","Missing, forged or stale signature")
        try: body=PaymentEvent.model_validate_json(raw)
        except ValidationError: fail(422,"INVALID_PAYMENT_EVENT","Invalid payment event")
        def apply():
            digest=hashlib.sha256(raw).hexdigest()
            with store.write() as db:
                existing=db.execute("SELECT * FROM payments WHERE event_id=?",(body.id,)).fetchone()
                if existing:
                    if existing["body_hash"]!=digest: fail(409,"PAYMENT_EVENT_CONFLICT","Duplicate event ID with different body")
                    return {"received":True,"duplicate":True,"order_id":existing["order_id"]}
                o=get_order(db,body.data.order_id)
                if int(body.data.amount*100)!=o["total_cents"]: fail(409,"AMOUNT_MISMATCH","Payment amount does not match order")
                if o["status"]=="CANCELLED": fail(409,"ORDER_CANCELLED","Order cancelled")
                now=time.time()
                db.execute("INSERT INTO payments VALUES(?,?,?,?)",(body.id,o["id"],digest,now))
                if not o["paid"]:
                    db.execute("UPDATE orders SET paid=1,updated=? WHERE id=?",(now,o["id"]))
                    event(db,o["id"],"payment_succeeded",body.id,now)
                return {"received":True,"duplicate":bool(o["paid"]),"order_id":o["id"]}
        return await asyncio.to_thread(apply)

    @app.get("/api/orders/{order_id}/track",responses={200:{"content":{"text/event-stream":{}},"description":"SSE tracking snapshots"}})
    async def track(order_id:str,request:Request,identity=Depends(actor)):
        def snapshot():
            with store.read() as db:
                db.execute("BEGIN")
                o=get_order(db,order_id); authorize_order(o,identity)
                latest=db.execute("SELECT coalesce(max(seq),0) FROM order_events WHERE order_id=?",(order_id,)).fetchone()[0]
                return {**projection(db,o,cfg),"version":latest}
        initial=await asyncio.to_thread(snapshot)
        async def stream():
            data=initial; previous=None; heartbeat=time.monotonic()
            while True:
                if await request.is_disconnected(): break
                serialized=canonical(data)
                if serialized!=previous:
                    yield f"event: tracking\ndata: {serialized}\n\n"
                    previous=serialized; heartbeat=time.monotonic()
                if data["status"] in ("DELIVERED","CANCELLED"): break
                if time.monotonic()-heartbeat>=10:
                    yield ": heartbeat\n\n"; heartbeat=time.monotonic()
                await asyncio.sleep(cfg.sse_interval)
                data=await asyncio.to_thread(snapshot)
        return StreamingResponse(stream(),media_type="text/event-stream",headers={"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no"})

    @app.post("/api/support/ask")
    def support(body:Ask,identity=Depends(actor)):
        role(identity,"customer","restaurant","admin")
        return answer_support(store,cfg,identity,body)

    # Demo clients never supply a payment target or amount. Only a new synthetic
    # order can be paid, and the signing secret never leaves the server.
    demos=set()
    @app.post("/api/demo")
    async def start_demo():
        import httpx
        if not cfg.eval_enabled or not cfg.webhook_secret:
            fail(404,"DEMO_DISABLED","Demo unavailable")
        if len(demos)>=6: fail(429,"DEMO_BUSY","Please retry in a minute")
        near={"lat":random.uniform(-48,-25),"lng":random.uniform(-145,-110)}
        dest={"lat":near["lat"]+.009,"lng":near["lng"]+.014}
        def client():
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://demo",trust_env=False)
        def auth(a): return {"Authorization":"Bearer "+a["token"]}
        async with client() as http:
            async def post(path,**kw):
                response=await http.post("/api/"+path,**kw)
                response.raise_for_status()
                return response.json()
            batch=await post("eval/actors",json=dict(riders=1,restaurants=1,customers=1,near=near))
            c,k,r=[batch[key][0] for key in ("customers","restaurants","riders")]
            order=await post("orders",headers={**auth(c),"Idempotency-Key":uid()},
                json=dict(restaurant_id=k["id"],total=150,pickup=near,dropoff=dest))
            oid=order["id"]
            raw=canonical(dict(id=uid(),type="payment.succeeded",data=dict(order_id=oid,amount=150))).encode()
            ts=str(int(time.time()))
            signature=hmac.new(cfg.webhook_secret.encode(),ts.encode()+b"."+raw,hashlib.sha256).hexdigest()
            await post("payments/webhook",content=raw,headers={"X-Signature":f"t={ts},v1={signature}"})
        async def drive():
            async with client() as http:
                async def update(path,a,body):
                    response=await http.post("/api/"+path,headers=auth(a),json=body)
                    response.raise_for_status()
                status=f"orders/{oid}/status"
                rider="riders/"+r["id"]
                for state in ("ACCEPTED","READY"):
                    await asyncio.sleep(4)
                    await update(status,k,{"status":state})
                for _ in range(24):
                    await asyncio.sleep(.5)
                    offers=(await http.get("/api/"+rider+"/offers",headers=auth(r))).json()["offers"]
                    if offers: break
                if not offers: raise RuntimeError("Demo offer unavailable")
                await update(rider+"/offers/"+offers[0]["offer_id"]+"/accept",r,{})
                await asyncio.sleep(4)
                await update(status,r,{"status":"PICKED_UP"})
                for step in range(7):
                    await update(rider+"/location",r,{key:near[key]+(dest[key]-near[key])*step/6 for key in near})
                    await asyncio.sleep(4)
                await update(status,r,{"status":"DELIVERED"})
        def finish(task):
            demos.discard(task)
            if not task.cancelled() and task.exception(): log.warning("Demo interrupted")
        task=asyncio.create_task(drive())
        demos.add(task)
        task.add_done_callback(finish)
        return JSONResponse({"order_id":oid,"token":c["token"]},headers={"Cache-Control":"no-store"})

    @app.get("/api/admin/metrics")
    def metrics(identity=Depends(actor)):
        role(identity,"admin")
        with store.read() as db:
            status={r["status"]:r["n"] for r in db.execute("SELECT status,count(*) n FROM orders GROUP BY status")}
            online=db.execute("SELECT count(*) FROM locations WHERE seen>?",(time.time()-cfg.offline_after,)).fetchone()[0]
            pending=db.execute("SELECT count(*) FROM dispatch_jobs").fetchone()[0]
            latency=db.execute("SELECT avg(assigned_at-ready_at) FROM orders WHERE assigned_at IS NOT NULL").fetchone()[0]
            return {"orders_by_status":status,"online_riders":online,"queued_orders":pending,"mean_assignment_seconds":latency}
    @app.get("/api/admin/delays")
    def delays(identity=Depends(actor)):
        role(identity,"admin")
        with store.read() as db:
            orders=db.execute("SELECT * FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created DESC LIMIT 500").fetchall()
            return {"orders":[{"id":o["id"],"status":o["status"],"delay_reason":classify_delay(projection(db,o,cfg))} for o in orders]}
    return app
app=create_app()
