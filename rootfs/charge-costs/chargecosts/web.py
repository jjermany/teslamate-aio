"""Small JSON-over-HTTPS helper (standard library only)."""
import json
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "teslamate-aio-charge-costs (+https://github.com/jjermany/teslamate-aio)"


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def request(url, params=None, headers=None, form=None, body=None, raw=False, timeout=30):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    where = urllib.parse.urlsplit(url)
    where = f"{where.netloc}{where.path}"  # never log query strings
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=timeout) as r:
            content = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode("utf-8", "replace").strip()
        raise HttpError(e.code, f"{where}: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HttpError(None, f"{where}: {getattr(e, 'reason', e)}") from None
    if raw:
        return content.decode("utf-8", "replace")
    try:
        return json.loads(content)
    except ValueError:
        raise HttpError(None, f"{where}: the answer was not JSON") from None
