"""Tesla Fleet API: sign-in and Supercharger billing history."""
import json
import secrets as pysecrets
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal

from . import web

AUTHORIZE_URL = "https://auth.tesla.com/oauth2/v3/authorize"
TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
SCOPES = "openid offline_access vehicle_device_data vehicle_charging_cmds"
KEY_PATH = "/.well-known/appspecific/com.tesla.3p.public-key.pem"
PAGE_SIZE = 25
HINTS = {
    401: "sign in again: charge-costs tesla-login",
    403: "enable Vehicle Charging Management for the app, then run charge-costs tesla-login again",
    412: "register the app first: charge-costs tesla-setup <domain>",
    421: "wrong region: set TESLA_FLEET_REGION to na or eu",
}


class NotSignedIn(Exception):
    pass


class Tesla:
    def __init__(self, cfg, store):
        self.cfg, self.store, self.base = cfg, store, cfg.fleet_base

    # -- sign-in ----------------------------------------------------------

    @property
    def redirect_uri(self):
        """TESLA_REDIRECT_URI, or else /callback on the domain that was set up."""
        if self.cfg.tesla_redirect_uri:
            return self.cfg.tesla_redirect_uri
        try:
            domain = self.store.get("tesla_domain")
        except RuntimeError:  # saved with another ENCRYPTION_KEY
            domain = None
        if not domain:
            raise ValueError("run charge-costs tesla-setup <domain> first, or set TESLA_REDIRECT_URI")
        return f"https://{domain}/callback"

    def signed_in(self):
        """Whether the saved sign-in still works."""
        try:
            self._access(force=True)
            return True
        except (NotSignedIn, web.HttpError, KeyError, ValueError, RuntimeError):
            return False  # RuntimeError: saved with another ENCRYPTION_KEY

    def login_url(self):
        state = pysecrets.token_urlsafe(16)
        return state, AUTHORIZE_URL + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": self.cfg.tesla_client_id,
            "redirect_uri": self.redirect_uri, "scope": SCOPES,
            "state": state, "prompt_missing_scopes": "true"})

    def finish_login(self, url, state):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url.strip()).query)
        if "code" not in q:
            raise ValueError(q.get("error_description", ["that address has no ?code= in it"])[0])
        if q.get("state") != [state]:
            raise ValueError("that address belongs to another sign-in attempt; start again")
        self._save(web.request(TOKEN_URL, form={
            "grant_type": "authorization_code", "client_id": self.cfg.tesla_client_id,
            "client_secret": self.cfg.tesla_client_secret, "code": q["code"][0],
            "audience": self.base, "redirect_uri": self.redirect_uri}))

    def register(self, domain):
        partner = web.request(TOKEN_URL, form={
            "grant_type": "client_credentials", "client_id": self.cfg.tesla_client_id,
            "client_secret": self.cfg.tesla_client_secret, "scope": SCOPES, "audience": self.base})
        return web.request(f"{self.base}/api/1/partner_accounts", body={"domain": domain},
                           headers={"Authorization": f"Bearer {partner['access_token']}"})

    def _save(self, token, previous=None):
        self.store.set("tesla_token", json.dumps({
            "access": token["access_token"],
            "refresh": token.get("refresh_token") or (previous or {}).get("refresh"),
            "expires": time.time() + int(token.get("expires_in", 28800))}))

    def _access(self, force=False):
        saved = self.store.get("tesla_token")
        if not saved:
            raise NotSignedIn("not signed in to Tesla yet; run: charge-costs tesla-login")
        token = json.loads(saved)
        if force or token["expires"] - 120 < time.time():
            self._save(web.request(TOKEN_URL, form={
                "grant_type": "refresh_token", "client_id": self.cfg.tesla_client_id,
                "refresh_token": token["refresh"]}), token)
            token = json.loads(self.store.get("tesla_token"))
        return token["access"]

    def _get(self, path, params):
        for attempt in (0, 1):
            try:
                return web.request(self.base + path, params,
                                   {"Authorization": f"Bearer {self._access(force=attempt == 1)}"})
            except web.HttpError as e:
                if e.status == 401 and attempt == 0:
                    continue
                hint = HINTS.get(e.status)
                raise web.HttpError(e.status, f"{e}{' -> ' + hint if hint else ''}") from None

    # -- billing ----------------------------------------------------------

    def history(self, vin, since):
        """Supercharger sessions of one car since a time, as bills."""
        seen, page = {}, 1
        while page <= 100:
            answer = self._get("/api/1/dx/charging/history", {
                "vin": vin, "startTime": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "pageNo": page, "pageSize": PAGE_SIZE})
            answer = answer.get("response") or answer
            rows = answer.get("data", []) if isinstance(answer, dict) else answer
            fresh = [r for r in rows if str(r.get("sessionId")) not in seen]
            seen.update((str(r.get("sessionId")), r) for r in fresh)
            # Some versions repeat the last page instead of sending an empty one.
            if len(rows) < PAGE_SIZE or not fresh:
                break
            page += 1
        bills = (to_bill(r, vin) for r in seen.values())
        return [b for b in bills if b and b["started_at"] >= since]


def _time(text):
    if not text:
        return None
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def to_bill(row, vin):
    """One billing record: energy, idle and congestion fees added together."""
    fees = row.get("fees") or []
    started = _time(row.get("chargeStartDateTime"))
    if not fees or not started:
        return None  # not billed yet
    total, kwh, currency = Decimal(0), None, None
    for fee in fees:
        currency = fee.get("currencyCode") or currency
        if fee.get("feeType") == "CHARGING" and (fee.get("uom") or "").lower() == "kwh":
            kwh = (kwh or 0) + sum(Decimal(str(fee.get(k) or 0))
                                   for k in ("usageBase", "usageTier1", "usageTier2", "usageTier3", "usageTier4"))
        if fee.get("pricingType") != "NO_CHARGE":
            total += Decimal(str(fee.get("totalDue") or 0))
    return dict(source="tesla", external_id=str(row.get("sessionId") or started.isoformat()),
                network="Tesla", station=row.get("siteLocationName"), vin=row.get("vin") or vin,
                started_at=started, ended_at=_time(row.get("chargeStopDateTime")), kwh=kwh or None,
                total=total.quantize(Decimal("0.01")), tax_rate=None, currency=currency or "USD")
