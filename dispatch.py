"""Durable database queue. HTTP handlers only enqueue; worker owns matching."""
import logging
import threading
import time
from .store import active_load, nearby, uid, event

log=logging.getLogger("tomato.dispatch")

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
            if pending["expires"]>now and loc and loc["seen"]>=now-settings.offline_after:
                db.execute("UPDATE dispatch_jobs SET due=? WHERE order_id=?",(min(pending["expires"],loc["seen"]+settings.offline_after),oid))
                return True
            db.execute("UPDATE offers SET state='EXPIRED' WHERE id=?",(pending["id"],))
            event(db,oid,"offer_expired",pending["id"],now)
        # Recent expired offers are not retried until cooldown, giving the next nearest a chance.
        skipped={r[0] for r in db.execute("SELECT rider_id FROM offers WHERE order_id=? AND state IN ('EXPIRED','CANCELLED') AND created>?",(oid,now-settings.retry_cooldown))}
        for dist,rider in nearby(db,order["pickup_lat"],order["pickup_lng"],settings.dispatch_radius_km,now,settings.offline_after):
            rid=rider["rider_id"]
            if rid in skipped or active_load(db,rid,now)>=rider["capacity"]: continue
            offer_id=uid()
            expires=now+settings.offer_ttl
            db.execute("INSERT INTO offers VALUES(?,?,?,'PENDING',?,?)",(offer_id,oid,rid,now,expires))
            db.execute("UPDATE dispatch_jobs SET due=?,attempts=attempts+1 WHERE order_id=?",(min(expires,rider["seen"]+settings.offline_after),oid))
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

