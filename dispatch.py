"""Durable database queue. HTTP handlers only enqueue; worker owns matching."""
import logging
import threading
import time
from .store import nearby, uid, event

log=logging.getLogger("tomato.dispatch")

from .store import distance_km

def matching_riders(db, order, settings, now, skipped):
    """Rank within the hard radius. Only compatible trips can share a route."""
    lat, lng = order["pickup_lat"], order["pickup_lng"]
    candidates = nearby(db, lat, lng, settings.dispatch_radius_km, now, settings.offline_after)
    # Count queued, unreserved orders near this kitchen, including the current one.
    demand = db.execute("""SELECT count(*) FROM dispatch_jobs j JOIN orders o ON j.order_id=o.id
        WHERE o.pickup_lat BETWEEN ? AND ? AND o.pickup_lng BETWEEN ? AND ?
        AND NOT EXISTS(SELECT 1 FROM offers f WHERE f.order_id=j.order_id
        AND f.state='PENDING' AND f.expires>?)""",
        (lat-.025,lat+.025,lng-.025,lng+.025,now)).fetchone()[0]
    # Read all active legs once inside the reservation transaction.
    routes = {}
    for trip in db.execute("""
        SELECT rider_id,pickup_lat,pickup_lng,dropoff_lat,dropoff_lng
        FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP')
        UNION ALL
        SELECT f.rider_id,o.pickup_lat,o.pickup_lng,o.dropoff_lat,o.dropoff_lng
        FROM offers f JOIN orders o ON o.id=f.order_id
        WHERE f.state='PENDING' AND f.expires>?""", (now,)):
        routes.setdefault(trip["rider_id"], []).append(trip)
    idle = sum(1 for dist,r in candidates if dist<=3 and r["rider_id"] not in skipped
               and r["rider_id"] not in routes)
    surge = demand > max(1,idle)
    for dist,rider in candidates:
        rid = rider["rider_id"]
        trips = routes.get(rid, ())
        if rid in skipped or len(trips)>=rider["capacity"]:
            continue
        # Conservative bound: distance between kitchens plus distance between destinations.
        # Keep the configured search radius fixed even during peaks.
        budget = 4.5 if surge else 2.5
        if any(distance_km(lat,lng,t["pickup_lat"],t["pickup_lng"])+
               distance_km(order["dropoff_lat"],order["dropoff_lng"],t["dropoff_lat"],t["dropoff_lng"])>budget
               for t in trips):
            continue
        yield rid, rider["seen"], ("surge" if surge else "normal"), bool(trips)

def process_one(store,settings):
    with store.write() as db:
        # Compute time only after acquiring write lock, so expired offers cannot win.
        now=time.time()
        job=db.execute("SELECT * FROM dispatch_jobs WHERE due<=? ORDER BY due,order_id LIMIT 1",(now,)).fetchone()
        if not job: return False
        oid=job["order_id"]
        order=db.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
        if not order or order["status"]!="READY" or order["rider_id"]:
            db.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(oid,)); return True
        pending=db.execute("SELECT * FROM offers WHERE order_id=? AND state='PENDING'",(oid,)).fetchone()
        if pending:
            loc=db.execute("SELECT seen FROM locations WHERE rider_id=?",(pending["rider_id"],)).fetchone()
            if pending["expires"]>now and loc and loc["seen"]>now-settings.offline_after:
                db.execute("UPDATE dispatch_jobs SET due=? WHERE order_id=?",(min(pending["expires"],loc["seen"]+settings.offline_after),oid))
                return True
            db.execute("UPDATE offers SET state='EXPIRED' WHERE id=?",(pending["id"],))
            event(db,oid,"offer_expired",pending["id"],now)
        # Recent expired offers are not retried until cooldown, giving the next nearest a chance.
        skipped={r[0] for r in db.execute("SELECT rider_id FROM offers WHERE order_id=? AND state IN ('EXPIRED','CANCELLED') AND created>?",(oid,now-settings.retry_cooldown))}
        for rid, seen, mode, shared in matching_riders(db,order,settings,now,skipped):
            event(db,oid,"dispatch_policy",mode+(":batch" if shared else ":single"),now)
            offer_id=uid()
            expires=now+settings.offer_ttl
            db.execute("INSERT INTO offers VALUES(?,?,?,'PENDING',?,?)",(offer_id,oid,rid,now,expires))
            db.execute("UPDATE dispatch_jobs SET due=?,attempts=attempts+1 WHERE order_id=?",(min(expires,seen+settings.offline_after),oid))
            event(db,oid,"offer_created",offer_id,now)
            return True
        db.execute("UPDATE dispatch_jobs SET due=?,attempts=attempts+1 WHERE order_id=?",(now+settings.retry_delay,oid))
        return True

class DispatchWorker:
    def __init__(self,store,settings):
        self.store,self.settings=store,settings
        self.stop_event=threading.Event()
        self.thread=threading.Thread(target=self.run,name="dispatch-worker",daemon=True)
    def start(self): self.thread.start()
    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=12)
    def run(self):
        while not self.stop_event.is_set():
            try:
                # Idle polling uses a reader, avoiding unnecessary writer lock.
                with self.store.read() as db:
                    due=db.execute("SELECT 1 FROM dispatch_jobs WHERE due<=? LIMIT 1",(time.time(),)).fetchone()
                if due:
                    process_one(self.store,self.settings)
                    continue
            except Exception:
                log.exception("dispatch attempt rolled back; durable job will retry")
            self.stop_event.wait(self.settings.dispatch_interval)

