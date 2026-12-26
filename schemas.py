"""Pydantic input contracts. A few common coordinate aliases are supported."""
from typing import Any, Literal
from decimal import Decimal
from pydantic import BaseModel, Field, AliasChoices, model_validator

class Coordinates(BaseModel):
    lat: float = Field(ge=-90,le=90,validation_alias=AliasChoices("lat","latitude"))
    lng: float = Field(ge=-180,le=180,validation_alias=AliasChoices("lng","lon","longitude"))

class ActorBatch(BaseModel):
    riders: int = Field(default=0,ge=0,le=1000)
    restaurants: int = Field(default=0,ge=0,le=1000)
    customers: int = Field(default=0,ge=0,le=1000)
    near: Coordinates
    rider_capacity: int = Field(default=2,ge=1,le=20)

class Item(BaseModel):
    name: str | None = Field(default=None,max_length=160)
    item_id: str | None = Field(default=None,max_length=160,validation_alias=AliasChoices("item_id","id","menu_item_id","product_id"))
    quantity: int = Field(default=1,ge=1,le=100,validation_alias=AliasChoices("quantity","qty"))
    price: Decimal | None = Field(default=None,gt=0,le=1000000,decimal_places=2,validation_alias=AliasChoices("price","unit_price","amount"))
    @model_validator(mode="after")
    def identify(self):
        if not (self.name or self.item_id): raise ValueError("An item needs name or item_id")
        return self

class OrderCreate(BaseModel):
    restaurant_id: str = Field(min_length=1,max_length=128,validation_alias=AliasChoices("restaurant_id","restaurantId"))
    customer_id: str | None = Field(default=None,max_length=128,validation_alias=AliasChoices("customer_id","customerId"))
    items: list[Item] = Field(default_factory=list,max_length=100)
    total: Decimal | None = Field(default=None,gt=0,le=1000000,decimal_places=2,validation_alias=AliasChoices("total","amount","total_amount"))
    pickup: Coordinates | None = Field(default=None,validation_alias=AliasChoices("pickup","pickup_location","restaurant_location"))
    dropoff: Coordinates | None = Field(default=None,validation_alias=AliasChoices("dropoff","delivery_location","customer_location","dropoff_location","destination","delivery"))
    @model_validator(mode="before")
    @classmethod
    def flat_coords(cls,value):
        if not isinstance(value,dict): return value
        v=dict(value)
        for target,prefixes in {"pickup":["pickup","restaurant"],"dropoff":["dropoff","delivery","customer"]}.items():
            if target not in v:
                for prefix in prefixes:
                    if prefix+"_lat" in v and prefix+"_lng" in v:
                        v[target]={"lat":v[prefix+"_lat"],"lng":v[prefix+"_lng"]}; break
        if "dropoff" not in v and isinstance(v.get("delivery_address"),dict) and ("lat" in v["delivery_address"] or "latitude" in v["delivery_address"]):
            v["dropoff"]=v["delivery_address"]
        return v
    @model_validator(mode="after")
    def validate_total(self):
        if self.items and all(i.price is not None for i in self.items):
            calculated=sum(i.price*i.quantity for i in self.items)
            if self.total is None: self.total=calculated
            elif self.total != calculated: raise ValueError("total must equal item prices times quantities")
        if self.total is None: raise ValueError("total or priced items are required")
        if self.total>1000000: raise ValueError("total too large")
        return self

class StatusChange(BaseModel):
    status: Literal["PLACED","ACCEPTED","READY","PICKED_UP","DELIVERED","CANCELLED"]
    @model_validator(mode="before")
    @classmethod
    def normalize(cls,v):
        if isinstance(v,dict):
            v=dict(v)
            status=v.get("status",v.get("new_status"))
            if isinstance(status,str): v["status"]=status.upper()
        return v

class PaymentData(BaseModel):
    order_id: str = Field(min_length=1,max_length=128)
    amount: Decimal = Field(gt=0,le=1000000,decimal_places=2)
class PaymentEvent(BaseModel):
    id: str=Field(min_length=1,max_length=128)
    type: Literal["payment.succeeded"]
    data: PaymentData

class Ask(BaseModel):
    question: str = Field(min_length=1,max_length=1000,validation_alias=AliasChoices("question","message","query"))
    order_id: str | None = Field(default=None,max_length=128,validation_alias=AliasChoices("order_id","orderId"))

class Login(BaseModel):
    id: str = Field(min_length=1,max_length=128)
    password: str = Field(min_length=1,max_length=256)

