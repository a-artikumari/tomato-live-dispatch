import math,time
from .store import distance_km
class ApiError(Exception):
    def __init__(self,status,code,message): self.status,self.code,self.message=status,code,message
def fail(status,code,message): raise ApiError(status,code,message)
def get_order(db,oid):
    o=db.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
    if not o: fail(404,"ORDER_NOT_FOUND","Order not found")
    return o
def authorize_order(o,a):
    r=a["role"]
    if r!="admin" and not (r=="customer" and o["customer_id"]==a["id"] or r=="restaurant" and o["restaurant_id"]==a["id"] or r=="rider" and o["rider_id"]==a["id"]): fail(403,"FORBIDDEN","Order does not belong to actor")
def route_plan(db,o,lat,lng):
    rows=db.execute("SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(o["rider_id"],)).fetchall()
    todo={r["id"]:[(r["pickup_lat"],r["pickup_lng"]) if r["status"]=="READY" else None,(r["dropoff_lat"],r["dropoff_lng"])] for r in rows}
    if len(todo)==2:
        return best_pair(todo,lat,lng)
    elapsed=0;plan=[]
    while todo:
        options=[]
        for oid,stops in todo.items():
            kind=0 if stops[0] else 1
            dest=stops[kind]
            options.append((distance_km(lat,lng,*dest),oid,kind,dest))
        dist,oid,kind,dest=min(options)
        elapsed+=dist*1.25/20*3600+(90 if kind==0 else 15)
        plan.append(dict(order_id=oid,stop="pickup" if kind==0 else "dropoff",lat=dest[0],lng=dest[1],eta_seconds=round(elapsed)))
        lat,lng=dest
        if kind==0: todo[oid][0]=None
        else:
            del todo[oid]
    return plan

def best_pair(todo,lat,lng):
    """Search all legal sequences (at most six). Break ties by customer wait."""
    def visit(remaining,point,elapsed,wait,path):
        if not remaining:
            yield elapsed,wait,path
            return
        for oid in sorted(remaining):
            pickup,drop=remaining[oid]
            dest=pickup or drop
            after=remaining.copy()
            if pickup:
                after[oid]=(None,drop)
            else:
                del after[oid]
            eta=elapsed+distance_km(*point,*dest)*225+(90 if pickup else 15)
            step=dict(order_id=oid,stop='pickup' if pickup else 'dropoff',
                      lat=dest[0],lng=dest[1],eta_seconds=round(eta))
            yield from visit(after,dest,eta,wait+(0 if pickup else eta),path+[step])
    return min(visit(todo,(lat,lng),0,0,[]),key=lambda result:result[:2])[2]

def route_eta(db,o,lat,lng):
    return next((s["eta_seconds"] for s in route_plan(db,o,lat,lng)
                 if s["order_id"]==o["id"] and s["stop"]=="dropoff"),None)
def projection(db,o,cfg):
    loc=None; online=False; eta=0 if o["status"]=="DELIVERED" else None
    if o["rider_id"] and o["status"] in ("READY","PICKED_UP"):
        l=db.execute("SELECT * FROM locations WHERE rider_id=?",(o["rider_id"],)).fetchone()
        if l:
            online=l["seen"]>time.time()-cfg.offline_after
            loc={"lat":l["lat"],"lng":l["lng"],"timestamp":l["seen"],"online":online}
            if online: eta=route_eta(db,o,l["lat"],l["lng"])
    return {"id":o["id"],"order_id":o["id"],"customer_id":o["customer_id"],"restaurant_id":o["restaurant_id"],"rider_id":o["rider_id"],"status":o["status"],"total":o["total_cents"]/100,"paid":bool(o["paid"]),"payment_status":"PAID" if o["paid"] else "PENDING","pickup":{"lat":o["pickup_lat"],"lng":o["pickup_lng"]},"dropoff":{"lat":o["dropoff_lat"],"lng":o["dropoff_lng"]},"location":loc,"rider_location":loc,"rider_online":online,"eta_seconds":eta,"eta_minutes":math.ceil(eta/60) if eta is not None else None,"created_at":o["created"],"updated_at":o["updated"],"ready_at":o["ready_at"],"assigned_at":o["assigned_at"],"refund_required":o["status"]=="CANCELLED" and bool(o["paid"])}
def classify_delay(o):
    s=o["status"]
    if s in ("DELIVERED","CANCELLED"): return "NONE"
    if not o["paid"]: return "PAYMENT_PENDING"
    if s=="PLACED": return "RESTAURANT_ACCEPTANCE_PENDING"
    if s=="ACCEPTED": return "FOOD_PREPARATION"
    if s=="READY" and not o["rider_id"]: return "AWAITING_RIDER"
    if not o["rider_online"]: return "RIDER_OFFLINE"
    if s=="READY": return "AWAITING_PICKUP"
    if time.time()-o["updated_at"]>2700: return "DELIVERY_TAKING_LONGER"
    return "IN_TRANSIT"
