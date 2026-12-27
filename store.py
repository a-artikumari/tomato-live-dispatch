"""Persistent transactional store and spatial rider index.

Every write uses a short BEGIN IMMEDIATE transaction: competing processes cannot
observe capacity and then both reserve the same slot. WAL allows concurrent reads.
"""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
import math
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
 id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
 capacity INTEGER NOT NULL DEFAULT 0 CHECK(capacity >= 0),
 lat REAL, lng REAL, password_hash TEXT
);
CREATE TABLE IF NOT EXISTS locations (
 rid INTEGER PRIMARY KEY, rider_id TEXT UNIQUE NOT NULL REFERENCES actors(id),
 lat REAL NOT NULL, lng REAL NOT NULL, seen REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS geo_index USING rtree(rid, min_lat, max_lat, min_lng, max_lng);
CREATE TRIGGER IF NOT EXISTS loc_insert AFTER INSERT ON locations BEGIN
 INSERT INTO geo_index VALUES(new.rid,new.lat,new.lat,new.lng,new.lng);
END;
CREATE TRIGGER IF NOT EXISTS loc_update AFTER UPDATE OF lat,lng ON locations BEGIN
 UPDATE geo_index SET min_lat=new.lat,max_lat=new.lat,min_lng=new.lng,max_lng=new.lng WHERE rid=new.rid;
END;
CREATE TRIGGER IF NOT EXISTS loc_delete AFTER DELETE ON locations BEGIN
 DELETE FROM geo_index WHERE rid=old.rid;
END;
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
 restaurant_id TEXT NOT NULL REFERENCES actors(id), rider_id TEXT REFERENCES actors(id),
 status TEXT NOT NULL CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
 total_cents INTEGER NOT NULL CHECK(total_cents>0), paid INTEGER NOT NULL DEFAULT 0,
 pickup_lat REAL NOT NULL,pickup_lng REAL NOT NULL,dropoff_lat REAL NOT NULL,dropoff_lng REAL NOT NULL,
 items TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,ready_at REAL,
 assigned_at REAL, picked_up_at REAL, delivered_at REAL
);
CREATE INDEX IF NOT EXISTS order_rider_state ON orders(rider_id,status);
CREATE INDEX IF NOT EXISTS active_trips ON orders(rider_id) WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP');
CREATE INDEX IF NOT EXISTS order_customer ON orders(customer_id,created);
CREATE TABLE IF NOT EXISTS idempotency (
 customer_id TEXT NOT NULL,key TEXT NOT NULL,fingerprint TEXT NOT NULL,
 order_id TEXT NOT NULL REFERENCES orders(id), PRIMARY KEY(customer_id,key)
);
CREATE TABLE IF NOT EXISTS offers (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),rider_id TEXT NOT NULL REFERENCES actors(id),
 state TEXT NOT NULL CHECK(state IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')),
 created REAL NOT NULL,expires REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE state='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE state='ACCEPTED';
CREATE INDEX IF NOT EXISTS offer_rider_state ON offers(rider_id,state,expires);
CREATE INDEX IF NOT EXISTS offer_order_history ON offers(order_id,created);
CREATE INDEX IF NOT EXISTS open_reservations ON offers(expires,rider_id,order_id) WHERE state='PENDING';
CREATE TABLE IF NOT EXISTS dispatch_jobs (
 order_id TEXT PRIMARY KEY REFERENCES orders(id), due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS job_due ON dispatch_jobs(due);
CREATE TABLE IF NOT EXISTS payments (
 event_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), body_hash TEXT NOT NULL, received REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT,order_id TEXT NOT NULL REFERENCES orders(id),type TEXT NOT NULL,at REAL NOT NULL,detail TEXT
);
CREATE INDEX IF NOT EXISTS recent_assignments ON orders(assigned_at DESC) WHERE assigned_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS recent_policy ON order_events(type,seq DESC);
CREATE INDEX IF NOT EXISTS online_since ON locations(seen);
CREATE INDEX IF NOT EXISTS event_by_order ON order_events(order_id,seq);
"""

def uid():
    return uuid.uuid4().hex

def distance_km(a, b, c, d):
    p1,p2 = math.radians(a),math.radians(c)
    h = math.sin((p2-p1)/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(math.radians(d-b)/2)**2
    return 6371 * 2 * math.asin(math.sqrt(min(1,max(0,h))))

class Store:
    def __init__(self,path):
        self.path = path
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        return db
    def initialize(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.read() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
    @contextmanager
    def read(self):
        db=self.connect()
        try: yield db
        finally: db.close()
    @contextmanager
    def write(self):
        with self.read() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

def event(db,order_id,kind,detail=None,now=None):
    db.execute("INSERT INTO order_events(order_id,type,at,detail) VALUES(?,?,?,?)",
               (order_id,kind,now if now is not None else time.time(),detail))

def enqueue(db,order_id,due):
    db.execute("INSERT INTO dispatch_jobs(order_id,due) VALUES(?,?) ON CONFLICT(order_id) DO UPDATE SET due=excluded.due",(order_id,due))

def active_load(db,rider_id,now):
    assigned=db.execute("SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider_id,)).fetchone()[0]
    reserved=db.execute("SELECT count(*) FROM offers WHERE rider_id=? AND state='PENDING' AND expires>?",(rider_id,now)).fetchone()[0]
    return assigned+reserved

def put_location(db,rider_id,lat,lng,now):
    db.execute("""INSERT INTO locations(rider_id,lat,lng,seen) VALUES(?,?,?,?)
      ON CONFLICT(rider_id) DO UPDATE SET lat=excluded.lat,lng=excluded.lng,seen=excluded.seen""",(rider_id,lat,lng,now))

def nearby(db,lat,lng,radius,now,offline_after):
    # RTree narrows the search; exact great-circle distance ranks candidates.
    dy=radius/110.574
    dx=min(180,radius/(111.32*max(0.001,abs(math.cos(math.radians(lat))))))
    left,right=lng-dx,lng+dx
    if left < -180:
        ranges=[(-180,right),(left+360,180)]
    elif right > 180:
        ranges=[(left,180),(-180,right-360)]
    else:
        ranges=[(left,right)]
    result=[]
    for lo,hi in ranges:
        rows=db.execute("""SELECT l.*,a.capacity FROM geo_index g
          JOIN locations l ON l.rid=g.rid JOIN actors a ON a.id=l.rider_id
          WHERE g.max_lat>=? AND g.min_lat<=? AND g.max_lng>=? AND g.min_lng<=?
          AND l.seen>? AND a.role='rider'""",(lat-dy,lat+dy,lo,hi,now-offline_after))
        for row in rows:
            dist=distance_km(lat,lng,row["lat"],row["lng"])
            if dist<=radius: result.append((dist,row))
    result.sort(key=lambda t:(t[0],t[1]["rider_id"]))
    return result
