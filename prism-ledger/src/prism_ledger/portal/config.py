"""Portal settings, read from the environment (the host's secret store), never from files."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    database_url: str          # portal_login through the transaction pooler; never the owner's URL
    supabase_url: str          # https://<ref>.supabase.co
    supabase_key: str          # the project's publishable (anon) key: public by design
    base_url: str              # this portal's origin, e.g. https://<project>.vercel.app
    token_pepper: str          # HMAC key for device tokens
    turnstile_site_key: str = ""  # public; the secret lives in Supabase's bot protection settings
    cron_secret: str = ""
    trust_proxy: bool = False  # take the client IP from the host's forwarding header (Vercel)
    session_hours: int = 24 * 7
    idle_minutes: int = 12 * 60
    history_days: int = 365

    @property
    def secure(self) -> bool:
        return self.base_url.startswith("https://")


def load(env=None) -> Config:
    env = os.environ if env is None else env
    missing = [k for k in ("PORTAL_DATABASE_URL", "SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "PORTAL_BASE_URL",
                           "PORTAL_TOKEN_PEPPER") if not env.get(k)]
    if missing:
        raise ConfigError("Missing portal settings: " + ", ".join(missing))
    base = env["PORTAL_BASE_URL"].rstrip("/")
    parsed = urlparse(base)
    local = parsed.hostname in ("127.0.0.1", "localhost")
    if parsed.scheme != "https" and not local:
        raise ConfigError("PORTAL_BASE_URL must be https:// (http only on localhost)")
    if not env["SUPABASE_URL"].startswith("https://") and not local:
        raise ConfigError("SUPABASE_URL must be https://")
    if len(env["PORTAL_TOKEN_PEPPER"]) < 32:
        raise ConfigError("PORTAL_TOKEN_PEPPER must be at least 32 random characters")
    return Config(
        database_url=env["PORTAL_DATABASE_URL"], supabase_url=env["SUPABASE_URL"].rstrip("/"),
        supabase_key=env["SUPABASE_PUBLISHABLE_KEY"], base_url=base, token_pepper=env["PORTAL_TOKEN_PEPPER"],
        turnstile_site_key=env.get("TURNSTILE_SITE_KEY", ""),
        cron_secret=env.get("CRON_SECRET", ""), trust_proxy=env.get("PORTAL_TRUST_PROXY") == "1",
        history_days=int(env.get("PORTAL_HISTORY_DAYS", "365")))
