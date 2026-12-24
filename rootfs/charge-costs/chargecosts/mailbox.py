"""Reads receipts over IMAP. Read-only: nothing is marked, moved or deleted."""
import email
import email.policy
import hashlib
import imaplib
import re
from datetime import datetime, timedelta, timezone

from . import receipts

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def parse_bytes(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


def message_key(message):
    return (message["Message-ID"] or "").strip() or hashlib.sha256(message.as_bytes()).hexdigest()


class Mailbox:
    def __init__(self, cfg):
        self.cfg = cfg

    def __enter__(self):
        self.imap = imaplib.IMAP4_SSL(self.cfg.mail_host, timeout=30)
        password = self.cfg.mail_password
        if self.cfg.mail_host.endswith("gmail.com"):
            password = password.replace(" ", "")
        self.imap.login(self.cfg.mail_user, password)
        status, data = self.imap.select('"' + self.cfg.mail_folder.replace('"', "") + '"', readonly=True)
        if status != "OK":
            raise RuntimeError(f"cannot open mail folder {self.cfg.mail_folder!r}")
        return self

    def __exit__(self, *exc):
        try:
            self.imap.logout()
        except Exception:
            pass

    def _fetch(self, uid, what):
        status, data = self.imap.uid("FETCH", uid, f"({what})")
        for item in data or []:
            if isinstance(item, tuple):
                return parse_bytes(item[1])

    def candidates(self, days):
        """Yields (key, headers, load) for mails that may be receipts."""
        day = datetime.now(timezone.utc) - timedelta(days=days)
        since = f"{day.day}-{MONTHS[day.month - 1]}-{day.year}"
        searches = [f'FROM "{domain}" SUBJECT "charging"' for domain in receipts.PARSERS]
        searches.append('SUBJECT "charging"')
        uids = []
        for search in searches:
            status, data = self.imap.uid("SEARCH", None, f"SINCE {since} {search}")
            if status == "OK" and data and data[0]:
                uids += [u for u in data[0].decode().split() if u not in uids]
        for uid in uids:
            headers = self._fetch(uid, "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)]")
            if headers is None:
                continue
            known = receipts.find_parser(headers["From"], headers["Subject"])
            if known or re.search(receipts.LOOKS_LIKE_RECEIPT, headers["Subject"] or "", re.I):
                yield message_key(headers), headers, lambda uid=uid: self._fetch(uid, "BODY.PEEK[]")
