import hashlib,hmac,secrets,time,jwt
from .domain import fail
def token_for(a,cfg):
    now=int(time.time())
    return jwt.encode({"sub":a["id"],"role":a["role"],"iat":now,"exp":now+cfg.token_hours*3600,"iss":"tomato-live","aud":"tomato-api"},cfg.jwt_secret,algorithm="HS256")
def verify_token(t,cfg):
    try: return jwt.decode(t,cfg.jwt_secret,algorithms=["HS256"],issuer="tomato-live",audience="tomato-api",options={"require":["sub","role","iat","exp"]})
    except jwt.PyJWTError: fail(401,"INVALID_TOKEN","Invalid or expired token")
def role(a,*roles):
    if a["role"] not in roles: fail(403,"FORBIDDEN","Role cannot perform action")
def self_rider(a,rid):
    role(a,"rider","admin")
    if a["role"]=="rider" and a["id"]!=rid: fail(403,"FORBIDDEN","Cannot act as another rider")
def password_hash(password):
    salt=secrets.token_hex(16)
    return salt+":"+hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),310000).hex()
def password_matches(password,stored):
    if not stored: return False
    salt,digest=stored.split(":")
    return hmac.compare_digest(digest,hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),310000).hex())

