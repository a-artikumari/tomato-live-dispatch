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
    selected=[]
    mode="deterministic_tools"
    if cfg.openai_key:
        try:
            from openai import OpenAI
            res=OpenAI(api_key=cfg.openai_key,timeout=5,max_retries=0).chat.completions.create(model=cfg.openai_model,messages=[{"role":"system","content":"Select order tools. Never author facts; tools are bound to authorized orders."},{"role":"user","content":payload.question}],tools=DEFS,tool_choice="required")
            for t in res.choices[0].message.tool_calls or []: selected.append(t.function.name)
            mode="llm_tool_selection"
        except Exception: log.warning("LLM unavailable; local tool selection")
    # Bind all tools to a single authorized order. No network I/O inside the snapshot.
    with store.read() as db:
        db.execute("BEGIN")
        def get_order_status():
            current=get_order(db,oid)
            authorize_order(current,a)
            return projection(db,current,cfg)
        def classify_order_delay():
            return {"delay_reason":classify_delay(facts)}
        def get_dispatch_history():
            count=db.execute("SELECT count(*) FROM offers WHERE order_id=? AND state='EXPIRED'",(oid,)).fetchone()[0]
            return {"expired_offers":count}
        facts=get_order_status()
        calls=[{"name":NAMES[0],"result":facts}]
        tools={NAMES[1]:classify_order_delay,"get_dispatch_history":get_dispatch_history}
        for name in dict.fromkeys(selected+list(tools)):
            if name in tools: calls.append({"name":name,"result":tools[name]()})
        results={c["name"]:c["result"] for c in calls}
        reason=results[NAMES[1]]["delay_reason"]
        expired=results["get_dispatch_history"]["expired_offers"]
    msg={"NONE":"The order is no longer in progress.","PAYMENT_PENDING":"Payment is not confirmed.","RESTAURANT_ACCEPTANCE_PENDING":"The restaurant has not accepted yet.","FOOD_PREPARATION":"The restaurant accepted your order and has not marked it ready.","AWAITING_RIDER":"Your food is ready; dispatch is finding a rider.","RIDER_OFFLINE":"The assigned rider has not sent a recent location ping.","AWAITING_PICKUP":"A rider has been assigned. Pickup is pending.","IN_TRANSIT":"The rider has picked up your food and is on the way.","DELIVERY_TAKING_LONGER":"Delivery has been in progress longer than 45 minutes."}[reason]
    answer=f"Order {oid} is {facts['status']}. {msg}"
    if expired and reason=="AWAITING_RIDER": answer+=f" Expired rider offers: {expired}."
    if facts["eta_minutes"] is not None and facts["status"]!="DELIVERED": answer+=f" Estimated arrival: about {facts['eta_minutes']} minutes."
    elif facts["status"] not in ("DELIVERED","CANCELLED"): answer+=" A reliable ETA is not available yet."
    import re
    if re.search(r'[ऀ-ॿ]|\b(kaha|kahan|kyu|kyun|kab|mera|der)\b',payload.question.lower()):
        explanation={
            'NONE':'ऑर्डर की प्रक्रिया समाप्त हो गई है।',
            'PAYMENT_PENDING':'भुगतान की पुष्टि बाकी है।',
            'RESTAURANT_ACCEPTANCE_PENDING':'रेस्तराँ ने अभी ऑर्डर स्वीकार नहीं किया है।',
            'FOOD_PREPARATION':'रेस्तराँ ने अभी खाना तैयार होने की पुष्टि नहीं की है।',
            'AWAITING_RIDER':'खाना तैयार है। राइडर की तलाश जारी है।',
            'RIDER_OFFLINE':'राइडर की नई लोकेशन उपलब्ध नहीं है।',
            'AWAITING_PICKUP':'राइडर मिल गया है। पिकअप बाकी है।',
            'IN_TRANSIT':'राइडर खाना लेकर रास्ते में है।',
            'DELIVERY_TAKING_LONGER':'पिकअप को 45 मिनट से अधिक हो गए हैं।'}[reason]
        answer=f"आपके ऑर्डर की स्थिति {facts['status']} है। {explanation}"
        if facts['status'] not in ('DELIVERED','CANCELLED'):
            minutes=facts['eta_minutes']
            answer+=f' अनुमानित समय लगभग {minutes} मिनट है।' if minutes is not None else ' अभी सही समय उपलब्ध नहीं है।'
    return {"answer":answer,"order_id":oid,"status":facts["status"],"delay_reason":reason,"eta_seconds":facts["eta_seconds"],"tool_calls":calls,"mode":mode,"grounded":True}
