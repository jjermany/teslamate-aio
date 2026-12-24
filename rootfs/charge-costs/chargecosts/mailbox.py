"""Reads receipts over IMAP. Read-only: nothing is marked, moved or deleted."""
import email
import email.policy
import hashlib
import imaplib
import ssl
from datetime import timedelta

from . import receipts

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def parse_bytes(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


def imap_day(day):
    return f"{day.day}-{MONTHS[day.month - 1]}-{day.year}"


def message_key(message):
    return (message["Message-ID"] or "").strip() or hashlib.sha256(message.as_bytes()).hexdigest()


class Mailbox:
    def __init__(self, cfg):
        self.cfg = cfg

    def __enter__(self):
        # Without a context imaplib does not check the server's certificate.
        self.imap = imaplib.IMAP4_SSL(self.cfg.mail_host, ssl_context=ssl.create_default_context(), timeout=30)
        password = self.cfg.mail_password
        if self.cfg.mail_at_gmail:
            password = password.replace(" ", "")
        self.imap.login(self.cfg.mail_user, password)
        for self.folder in self.cfg.mail_folders:
            status, data = self.imap.select('"' + self.folder.replace('"', "") + '"', readonly=True)
            if status == "OK":
                break
        else:
            raise RuntimeError(f"cannot open mail folder {self.folder!r}")
        # UIDs name the same email until the server changes UIDVALIDITY. With
        # it, an email that was dealt with can be skipped without a download.
        validity = self.imap.response("UIDVALIDITY")[1][0]
        self.name = hashlib.sha256(b"\n".join(
            [self.cfg.mail_host.encode(), self.cfg.mail_user.encode(), self.folder.encode(), validity])
        ).hexdigest() if validity else None
        self.not_receipts, self.complete = [], True
        return self

    def __exit__(self, *exc):
        try:
            self.imap.logout()
        except Exception:
            pass

    def _fetch(self, uid, what):
        status, data = self.imap.uid("FETCH", uid, f"({what})")
        for item in (data or []) if status == "OK" else []:
            if isinstance(item, tuple):
                return parse_bytes(item[1])

    def candidates(self, days, skip=()):
        """Yields (uid, key, headers, load) for mails that may be receipts, except Tesla's own.

        `days`: (first, last) days of arrival to search; last may be None.
        `skip`: UIDs that need no second look; nothing is downloaded for them.
        Afterwards `not_receipts` holds the UIDs of the emails from Tesla,
        and `complete` is False if the server refused a search or did not
        hand over an email's headers: the search has to be done again.
        """
        # Networks with their own parser, and anything that may be a receipt
        # from another one. What it really is shows only in the email itself.
        searches = [f'FROM "{domain}" SUBJECT "charging"' for domain in receipts.PARSERS]
        searches += ['SUBJECT "charging"', 'BODY "kWh"']
        uids, self.complete = [], True
        for first, last in days:
            when = f"SINCE {imap_day(first)}"
            if last is not None:
                when += f" BEFORE {imap_day(last + timedelta(days=1))}"  # BEFORE leaves that day out
            for search in searches:
                status, data = self.imap.uid("SEARCH", None, f"{when} {search}")
                if status != "OK":
                    self.complete = False
                elif data and data[0]:
                    uids += [u for u in data[0].decode().split() if u not in uids]
        self.not_receipts = []
        for uid in uids:
            if uid in skip:
                continue
            headers = self._fetch(uid, "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)]")
            if headers is None:
                self.complete = False
                continue
            if receipts.from_tesla(headers["From"]):
                self.not_receipts.append(uid)  # Supercharger bills come from Tesla's billing history
            else:
                yield uid, message_key(headers), headers, lambda uid=uid: self._fetch(uid, "BODY.PEEK[]")
