"""Runtime settings. No credentials are committed."""
import os
import secrets
from dataclasses import dataclass, field

def flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in {"1", "true", "yes", "on"}

@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: os.getenv("DATABASE_PATH", "data/tomato.db"))
    jwt_secret: str = field(default_factory=lambda: os.getenv("JWT_SECRET") or secrets.token_urlsafe(48))
    webhook_secret: str = field(default_factory=lambda: os.getenv("PAYMENT_WEBHOOK_SECRET", os.getenv("WEBHOOK_SECRET", "")))
    eval_enabled: bool = field(default_factory=lambda: flag("ENABLE_EVAL_HOOKS", os.getenv("ENABLE_EVAL", "false")))
    offer_ttl: float = 30
    offline_after: float = 60
    dispatch_radius_km: float = field(default_factory=lambda: float(os.getenv("DISPATCH_RADIUS_KM", "8")))
    dispatch_interval: float = 0.2
    retry_delay: float = 2
    retry_cooldown: float = 60
    sse_interval: float = 0.5
    token_hours: int = 48
    rate_limit: bool = field(default_factory=lambda: flag("RATE_LIMIT", "true"))
    openai_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))
    openai_model: str = field(default_factory=lambda: os.getenv("OPENAI_MODEL", "gpt-4.1-mini"))
    demo_password: str = field(default_factory=lambda: os.getenv("DEMO_PASSWORD", ""))

