"""Looks up the posted price of a fast charger for a place and a time.

Two sources:
- DCFC Tracker's API (needs a key): hour-by-hour schedules, member rates.
- ev-price-feed (free, updated daily): one price per station for most
  networks. Its Tesla prices are the non-Tesla rate, so it is not used for
  Superchargers. It also keeps a snapshot of every day's prices, which gives
  older sessions the price of the day they happened.
"""
import math
import time
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import web

RADIUS_M = 300
CENT = Decimal("0.01")

STATES = dict(zip(
    """Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|Georgia|
Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|
Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|
North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|
Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming""".replace("\n", "").split("|"),
    """AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH
OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY""".split()))


class NoPrice(Exception):
    """No usable price; the message says why."""


@dataclass
class Price:
    station: str
    network: str
    source: str
    per_kwh: Decimal | None = None
    per_minute: Decimal | None = None
    session_fee: Decimal = Decimal(0)
    note: str = ""

    def cost(self, kwh, minutes):
        if self.per_kwh is not None:
            if kwh is None:
                raise NoPrice("TeslaMate recorded no energy for this session")
            return self.per_kwh * kwh + self.session_fee
        if self.per_minute is None:
            raise NoPrice(f"no price published for {self.station}")
        if minutes is None:
            raise NoPrice("TeslaMate recorded no duration for this session")
        return self.per_minute * minutes + self.session_fee

    def describe(self):
        rate = f"${self.per_kwh}/kWh" if self.per_kwh is not None else f"${self.per_minute}/min"
        return f"{self.network}, {self.station}: {rate} ({self.source}{'; ' + self.note if self.note else ''})"


def metres(lat1, lon1, lat2, lon2):
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6371000 * math.hypot(x, math.radians(lat2 - lat1))


def is_tesla(network):
    return (network or "").lower().startswith("tesla")


def nearest(stations, session):
    """The station the car was at, or NoPrice if that is not clear.

    `stations` are (network, lat, lon, record).
    """
    near = sorted(((metres(session["lat"], session["lon"], lat, lon), network, record)
                   for network, lat, lon, record in stations if lat is not None and lon is not None),
                  key=lambda x: x[0])
    near = [s for s in near if s[0] <= RADIUS_M and is_tesla(s[1]) == session["tesla"]]
    if not near:
        raise NoPrice("no matching station listed at this location")
    best = near[0]
    # Two networks can share a parking lot; only trust a clear winner.
    for other in near[1:]:
        if other[1] != best[1] and other[0] < max(2 * best[0], best[0] + 60):
            raise NoPrice(f"{best[1]} and {other[1]} are both at this location")
    return best[2]


def _minutes(text):
    hours, minutes = text.split(":")[:2]
    return int(hours) * 60 + int(minutes)


def window_rate(windows, moment, start, end, rate):
    """Rate of the local-time window containing `moment`; may wrap midnight."""
    now = moment.hour * 60 + moment.minute
    for w in windows or []:
        a, b = _minutes(w[start]), _minutes(w[end])
        inside = a <= now < b if a < b else (now >= a or now < b)
        if inside and w.get(rate) is not None:
            return w[rate]
    return None


def _dec(value):
    return None if value is None else Decimal(str(value))


class DcfcApi:
    name = "DCFC Tracker"

    def __init__(self, cfg):
        self.url, self.headers = cfg.dcfc_url, {"Authorization": f"Bearer {cfg.dcfc_key}"}

    def lookup(self, session):
        lat, lon = session["lat"], session["lon"]
        dlat = RADIUS_M / 111000
        dlon = dlat / max(0.1, math.cos(math.radians(lat)))
        found = web.request(f"{self.url}/stations", {
            "south": f"{lat - dlat:.5f}", "north": f"{lat + dlat:.5f}",
            "west": f"{lon - dlon:.5f}", "east": f"{lon + dlon:.5f}"}, self.headers)["data"]
        station = nearest([(s["network"], s["lat"], s["lng"], s) for s in found], session)
        detail = web.request(f"{self.url}/stations/{station['id']}", None, self.headers)
        pricing = detail.get("pricing")
        if not pricing:
            raise NoPrice(f"no price published for {station['name']}")
        if (pricing.get("unit") or "").lower() != "kwh":
            raise NoPrice(f"{station['name']} is not priced per kWh")
        # Teslas pay the "member" rate at Superchargers. Elsewhere a paid
        # membership cannot be assumed.
        wanted = ("member", "single") if session["tesla"] else ("public", "single")
        track = next((t for kind in wanted for t in pricing["tracks"] if t["type"] == kind), None)
        if track is None:
            raise NoPrice(f"no {wanted[0]} rate published for {station['name']}")
        moment = session["started_at"].astimezone(ZoneInfo(detail["timeZone"]))
        rate, note = window_rate(track.get("schedule"), moment, "from", "to", "rate"), f"rate at {moment:%H:%M}"
        if rate is None:
            rate, note = track.get("flatRate"), "flat rate"
        if rate is None:
            raise NoPrice(f"no rate published for {station['name']} at {moment:%H:%M}")
        return Price(station["name"], station.get("networkName") or station["network"], self.name,
                     per_kwh=_dec(rate), note=note)


class Feed:
    name = "ev-price-feed"

    def __init__(self, cfg):
        self.url, self.tz, self.cache, self.days = cfg.feed_url, cfg.tz, {}, {}

    def _state(self, code):
        at, stations = self.cache.get(code, (0, None))
        if stations is None or time.monotonic() - at > 3 * 3600:
            stations = web.request(f"{self.url}/states/{code}.json", timeout=60)["stations"]
            self.cache[code] = (time.monotonic(), stations)
        return stations

    def _day(self, date):
        """Prices of one day: station -> [per kWh, per minute, off-peak]."""
        if date not in self.days:
            try:
                self.days[date] = web.request(f"{self.url}/history/{date}.json", timeout=60)
            except web.HttpError as e:
                if e.status != 404:
                    raise
                self.days[date] = None
        return self.days[date]

    def lookup_past(self, session):
        """Price on the day of an older session, or the closest day within 3."""
        station, moment = self._station(session), session["started_at"].astimezone(self.tz)
        for offset in (0, -1, 1, -2, 2, -3, 3):
            date = moment.date() + timedelta(days=offset)
            snapshot = self._day(date)
            if snapshot is None:
                continue
            found = snapshot.get(station["station_ref"])
            if not found:
                raise NoPrice(f"no price was published for {station['name']} on {date}")
            per_kwh, per_minute, off_peak = found
            if per_kwh is None and per_minute is None:
                raise NoPrice(f"no price was published for {station['name']} on {date}")
            note = f"price on {date}"
            if per_kwh is not None and off_peak is not None:
                # Today's hours tell whether that was a cheap period.
                windows = station.get("time_of_day") or []
                now = window_rate(windows, moment, "start", "end", "price_per_kwh")
                if now is not None and now == min(w["price_per_kwh"] for w in windows):
                    per_kwh, note = off_peak, note + ", off-peak"
                else:
                    note += ", peak rate"
            # The saved prices have no session fee: the station's fee of today.
            return Price(station["name"], station["network"], self.name, per_kwh=_dec(per_kwh),
                         per_minute=_dec(per_minute), session_fee=_dec(station.get("session_fee")) or Decimal(0),
                         note=note)
        raise NoPrice(f"no prices were saved around {moment.date()}")

    def _station(self, session):
        if session["tesla"]:
            raise NoPrice("Superchargers are not priced here; needs DCFC_API_KEY or Tesla's bill")
        code = STATES.get(session["state"] or "")
        if not code:
            raise NoPrice("the session has no US state in TeslaMate")
        return nearest([(s["network"], s["lat"], s["lon"], s) for s in self._state(code)], session)

    def lookup(self, session):
        s = self._station(session)
        price = Price(s["name"], s["network"], self.name, session_fee=_dec(s.get("session_fee")) or Decimal(0))
        if s.get("free"):
            price.per_kwh = Decimal(0)
            return price
        # The feed gives station-local hours without a zone.
        moment = session["started_at"].astimezone(self.tz)
        rate = window_rate(s.get("time_of_day"), moment, "start", "end", "price_per_kwh")
        if rate is not None:
            price.note = f"rate at {moment:%H:%M}"
        else:
            rate = s.get("price_per_kwh")
            if s.get("off_peak_price") is not None and not s.get("time_of_day"):
                price.note = "peak rate; off-peak hours are not published"
        if rate is not None:
            price.per_kwh = _dec(rate)
        elif s.get("per_minute") is not None:
            price.per_minute = _dec(s["per_minute"])
        else:
            raise NoPrice(f"no price published for {s['name']}")
        return price


class Prices:
    def __init__(self, cfg):
        self.sources = ([DcfcApi(cfg)] if cfg.dcfc_key else []) + [Feed(cfg)]

    def lookup(self, session, past=False):
        """First source with an answer. Raises NoPrice with all reasons.

        `past`: today's price no longer applies, use the price of that day.
        """
        if session["lat"] is None or session["lon"] is None:
            raise NoPrice("the session has no location")
        reasons = []
        for source in self.sources[-1:] if past else self.sources:
            try:
                return source.lookup_past(session) if past else source.lookup(session)
            except (NoPrice, web.HttpError) as e:
                reasons.append(f"{source.name}: {e}")
            except (KeyError, TypeError, ValueError) as e:
                reasons.append(f"{source.name}: unexpected data ({type(e).__name__}: {e})")
        raise NoPrice("; ".join(reasons))
