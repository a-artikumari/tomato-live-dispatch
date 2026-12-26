import logging
from .domain import get_order,authorize_order,projection,classify_delay,fail
log=logging.getLogger("tomato.support")
NAMES=["get_order_status","classify_order_delay"]
DEFS=[{"type":"function","function":{"name":n,"description":d,"parameters":{"type":"object","properties":{},"additionalProperties":False}}} for n,d in zip(NAMES,["Read the authenticated order status, location and ETA.","Classify delay based on actual order facts."])]
def answer_support(store,cfg,a,payload):
    with store.read() as db:
        db.execute("BEGIN")
        oid=payload.order_id
        if not oid:
            if a["role"]!="customer": fail(422,"ORDER_REQUIRED","Provide order_id")
            found=db.execute("SELECT id FROM orders WHERE customer_id=? ORDER BY created DESC LIMIT 1",(a["id"],)).fetchone()
            if not found: fail(404,"ORDER_NOT_FOUND","Customer has no order")
            oid=found["id"]
        o=get_order(db,oid); authorize_order(o,a)
        facts=projection(db,o,cfg)
    reason=classify_delay(facts)
    calls=[]
    def call_tool(name):
        if name in NAMES and not any(c["name"]==name for c in calls):
            calls.append({"name":name,"result":facts if name==NAMES[0] else {"delay_reason":reason}})
    mode="deterministic_tools"
    if cfg.openai_key:
        try:
            from openai import OpenAI
            res=OpenAI(api_key=cfg.openai_key,timeout=5,max_retries=0).chat.completions.create(model=cfg.openai_model,messages=[{"role":"system","content":"Select order tools. Never author facts; tools are bound to authorized orders."},{"role":"user","content":payload.question}],tools=DEFS,tool_choice="required")
            for t in res.choices[0].message.tool_calls or []: call_tool(t.function.name)
            mode="llm_tool_selection"
        except Exception: log.warning("LLM unavailable; local tool selection")
    for n in NAMES: call_tool(n)
    msg={"NONE":"The order is no longer in progress.","PAYMENT_PENDING":"Payment is not confirmed.","RESTAURANT_ACCEPTANCE_PENDING":"The restaurant has not accepted yet.","FOOD_PREPARATION":"The restaurant is preparing your food.","AWAITING_RIDER":"Your food is ready; dispatch is finding a rider.","RIDER_OFFLINE":"The assigned rider has not sent a recent location ping.","AWAITING_PICKUP":"The rider is assigned and heading to pickup.","IN_TRANSIT":"The rider has picked up your food and is on the way.","DELIVERY_TAKING_LONGER":"Delivery has been in progress longer than 45 minutes."}[reason]
    answer=f"Order {oid} is {facts['status']}. {msg}"
    if facts["eta_minutes"] is not None and facts["status"]!="DELIVERED": answer+=f" Estimated arrival: about {facts['eta_minutes']} minutes."
    elif facts["status"] not in ("DELIVERED","CANCELLED"): answer+=" A reliable ETA is not available yet."
    return {"answer":answer,"order_id":oid,"status":facts["status"],"delay_reason":reason,"eta_seconds":facts["eta_seconds"],"tool_calls":calls,"mode":mode,"grounded":True}

