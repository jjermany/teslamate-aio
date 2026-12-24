"""Settings, all from environment variables."""
import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _s(name, default=""):
    # An empty template field means "not set".
    return (os.environ.get(name) or "").strip() or default


def _i(name, default):
    value = _s(name)
    try:
        return int(value) if value else default
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {value!r}")


def _tz():
    name = _s("TZ", "UTC")
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


FLEET_URLS = {
    "na": "https://fleet-api.prd.na.vn.cloud.tesla.com",
    "eu": "https://fleet-api.prd.eu.vn.cloud.tesla.com",
}


@dataclass
class Config:
    enabled: bool = field(default_factory=lambda: _s("CHARGE_COSTS_ENABLED").lower() in ("1", "true", "yes", "on"))
    interval: int = field(default_factory=lambda: max(60, _i("CHARGE_COSTS_INTERVAL", 180)))
    lookback_days: int = field(default_factory=lambda: _i("CHARGE_COSTS_LOOKBACK_DAYS", 90))
    estimate_days: int = field(default_factory=lambda: _i("CHARGE_COSTS_ESTIMATE_DAYS", 3))
    tax_percent: str = field(default_factory=lambda: _s("CHARGE_COSTS_TAX_PERCENT"))
    currency: str = field(default_factory=lambda: _s("CHARGE_COSTS_CURRENCY", "USD").upper())
    tz: ZoneInfo = field(default_factory=_tz)

    feed_url: str = field(default_factory=lambda: _s(
        "PRICE_FEED_URL", "https://mjyousse.github.io/ev-price-feed").rstrip("/"))
    dcfc_key: str = field(default_factory=lambda: _s("DCFC_API_KEY"))
    dcfc_url: str = field(default_factory=lambda: _s("DCFC_API_URL", "https://dcfctracker.com/api/v1").rstrip("/"))

    mail_host: str = field(default_factory=lambda: _s("RECEIPT_IMAP_HOST", "imap.gmail.com"))
    mail_user: str = field(default_factory=lambda: _s("RECEIPT_IMAP_USER"))
    # Google shows app passwords in groups of four; the spaces are not part of it.
    mail_password: str = field(default_factory=lambda: _s("RECEIPT_IMAP_PASSWORD"))
    # Empty: all mail at Gmail, where a filter may have archived the receipt; INBOX elsewhere.
    mail_folder: str = field(default_factory=lambda: _s("RECEIPT_IMAP_FOLDER"))

    tesla_client_id: str = field(default_factory=lambda: _s("TESLA_CLIENT_ID"))
    tesla_client_secret: str = field(default_factory=lambda: _s("TESLA_CLIENT_SECRET"))
    tesla_redirect_uri: str = field(default_factory=lambda: _s("TESLA_REDIRECT_URI"))
    tesla_region: str = field(default_factory=lambda: _s("TESLA_FLEET_REGION", "na").lower())
    tesla_url: str = field(default_factory=lambda: _s("TESLA_FLEET_API_URL"))

    encryption_key: str = field(default_factory=lambda: _s("ENCRYPTION_KEY"))
    db: dict = field(default_factory=lambda: dict(
        host=_s("DATABASE_HOST", "127.0.0.1"), port=_i("DATABASE_PORT", 5432),
        dbname=_s("DATABASE_NAME", "teslamate"), user=_s("DATABASE_USER", "teslamate"),
        password=_s("DATABASE_PASS", "teslamate"), connect_timeout=10,
        application_name="charge-costs"))

    @property
    def mail_enabled(self):
        return bool(self.mail_user and self.mail_password)

    @property
    def mail_at_gmail(self):
        return self.mail_host.lower().endswith(("gmail.com", "googlemail.com"))

    @property
    def mail_folders(self):
        """The folders to try, in order. A folder that was set is the only one."""
        if self.mail_folder:
            return [self.mail_folder]
        return ["[Gmail]/All Mail", "INBOX"] if self.mail_at_gmail else ["INBOX"]

    @property
    def tesla_enabled(self):
        return bool(self.tesla_client_id)

    @property
    def fleet_base(self):
        if self.tesla_url:
            return self.tesla_url.rstrip("/")
        if self.tesla_region not in FLEET_URLS:
            raise ValueError("TESLA_FLEET_REGION must be na or eu")
        return FLEET_URLS[self.tesla_region]
