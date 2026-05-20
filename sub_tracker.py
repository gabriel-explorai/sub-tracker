"""Scan Gmail for invoices, detect subscriptions, post to Discord."""

from __future__ import annotations

import argparse
import base64
import calendar
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path

import requests
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
HERE = Path(__file__).parent

load_dotenv(HERE / ".env")

# Relative paths resolve against this script's directory. CREDS_FILE (the OAuth
# client) is shared by all accounts; give each Gmail account its own TOKEN_FILE.
CREDS_FILE = HERE / Path(os.environ.get("GOOGLE_CREDENTIALS_FILE", "credentials.json"))
TOKEN_FILE = HERE / Path(os.environ.get("GOOGLE_TOKEN_FILE", "token.json"))

# A subscription's last charge must fall within this window to count as active.
ACTIVE_DAYS = 60

# Slack (in days) when matching a recurring billing day across months.
DAY_TOLERANCE = 3

# Default look-ahead window (days) for the "upcoming" reminder mode.
UPCOMING_DAYS = 16

# "-category:promotions" drops marketing blasts, whose template product prices
# were being misread as recurring charges.
GMAIL_QUERY = (
    "("
    'invoice OR receipt OR "payment received" OR "your payment" '
    'OR "thanks for your payment" OR subscription OR "auto-renewed" '
    "OR membership OR adhésion OR credit OR plan "
    'OR facture OR "reçu" OR "paiement reçu" OR "votre paiement" '
    'OR "merci pour votre paiement" OR abonnement '
    'OR "renouvellement automatique" OR "renouvelé automatiquement"'
    ") "
    "-category:promotions newer_than:12m"
)

# Card / payment-method expiry warnings (English + French).
CARD_QUERY = (
    "("
    '"card is expiring" OR "card will expire" OR "card expires" '
    'OR "expiring card" OR "card has expired" OR "card expired" '
    'OR "expiring credit card" OR "update your payment method" '
    'OR "update your card" OR "update your payment details" '
    'OR "votre carte expire" OR "carte arrive à expiration" '
    'OR "expiration de votre carte" OR "carte de crédit expire" '
    'OR "mettre à jour votre carte" OR "mettre à jour votre mode de paiement"'
    ") "
    "newer_than:12m"
)

# Dollar amounts only (Canada). Handles English style ("$1,234.56") and
# French-Canadian style ("1 234,56 $" — space thousands, comma decimal).
_CUR = r"(?:USD|US\$|CAD|CA\$|\$CA|C\$|\$)"
_NUM = r"(?:\d{1,3}(?:[   ,]\d{3})+|\d+)[.,]\d{2}(?!\d)"
AMOUNT_RE = re.compile(
    rf"{_CUR}\s?({_NUM})|({_NUM})\s?{_CUR}",
    re.IGNORECASE,
)
TAG_RE = re.compile(r"<[^>]+>")
SKIP_DOMAINS = {"gmail.com", "google.com"}

# Membership / plan / auto-renewal language (English + French) — flags recurring
# subscriptions that state no amount (e.g. Audible and Claude "credit" emails).
# Tuned for recall: a false positive here is cheaper than a missed subscription.
MEMBERSHIP_RE = re.compile(
    "|".join(
        [
            # Auto-renewal — English
            r"auto[- ]?renew\w*",
            r"automatic(?:ally)?\s+renew\w*",
            r"renew\w*\s+automatic\w*",
            r"will\s+renew",
            r"renews?\s+on\b",
            # Auto-renewal — French
            r"renouvel\w*\s+automati\w*",
            r"automati\w*\s+renouvel\w*",
            r"se\s+renouvel\w*",
            r"sera\s+renouvel\w*",
            r"reconduction(?:\s+tacite)?",
            r"tacitement\s+reconduit\w*",
            # Membership / plan / credit signals (often no amount stated)
            r"\bmembership\b",
            r"\badh[ée]sion\b",
            r"new\s+(?:\w+\s+){0,3}credits?\b(?!\s*cards?\b)",
            r"monthly\s+(?:\w+\s+){0,3}credits?\b(?!\s*cards?\b)",
            r"credits?\s+to\s+use",
            r"credits?\s+(?:for|on)\s+(?:your|the)\b",
            r"welcome\s+to\s+(?:the\s+)?[\w ]{0,25}\bplan\b",
        ]
    ),
    re.IGNORECASE,
)

# Senders whose marketing emails carry auto-renewal fine print for a product
# they advertise (not one you hold). Indistinguishable from a real renewal
# notice, so these are skipped by domain.
MEMBERSHIP_SKIP = {"students.udemy.com", "uber.com"}


def gmail_service():
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDS_FILE.exists():
                sys.exit(
                    f"Missing OAuth client file: {CREDS_FILE}. "
                    "Set GOOGLE_CREDENTIALS_FILE in .env or see README.md for setup."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def walk_parts(payload):
    """Yield a MIME payload and every nested sub-part, depth-first."""
    yield payload
    for part in payload.get("parts", []) or []:
        yield from walk_parts(part)


def extract_body(payload) -> str:
    """Return the message body as plain text, preferring text/plain over HTML."""
    text_plain, text_html = "", ""
    for part in walk_parts(payload):
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if not data:
            continue
        decoded = base64.urlsafe_b64decode(data + "===").decode("utf-8", "ignore")
        if mime == "text/plain" and not text_plain:
            text_plain = decoded
        elif mime == "text/html" and not text_html:
            text_html = decoded
    if text_plain:
        return text_plain
    return unescape(TAG_RE.sub(" ", text_html))


def _parse_amount(raw: str) -> float:
    """Parse a matched amount, treating the last "." or "," as the decimal point."""
    raw = raw.replace(" ", "").replace(" ", "").replace(" ", "")
    cut = max(raw.rfind(","), raw.rfind("."))
    integer = re.sub(r"[.,]", "", raw[:cut])
    return float(f"{integer}.{raw[cut + 1 :]}")


def find_amount(body: str) -> float | None:
    """Return the first plausible dollar amount in the text, or None."""
    for m in AMOUNT_RE.finditer(body):
        try:
            value = _parse_amount(m.group(1) or m.group(2))
        except ValueError:
            continue
        if 0.5 <= value <= 5000:
            return value
    return None


def sender_domain(from_header: str) -> str:
    """Extract the lowercased domain from a From header."""
    _, addr = parseaddr(from_header)
    return addr.split("@")[-1].lower() if "@" in addr else addr.lower()


def skip_sender(domain: str) -> bool:
    """True for senders that never represent a real subscription charge — no
    domain, a known-noise domain, or a newsletter sender."""
    return not domain or domain in SKIP_DOMAINS or "newsletter" in domain


def fetch_messages(svc, query: str):
    """Yield each full message matching the Gmail search query."""
    ids = []
    page_token = None
    while True:
        resp = (
            svc.users()
            .messages()
            .list(userId="me", q=query, pageToken=page_token, maxResults=500)
            .execute()
        )
        ids.extend(m["id"] for m in resp.get("messages", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    for msg_id in ids:
        yield (
            svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
        )


def message_date(msg, headers) -> datetime:
    """Return the message date as a UTC-aware datetime."""
    try:
        date = parsedate_to_datetime(headers.get("date", ""))
    except (TypeError, ValueError):
        date = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=timezone.utc)
    # Headers with "-0000" (unknown zone) parse as naive — pin them to UTC.
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date


def parse_invoice(msg):
    """Return (domain, amount, date, is_membership), or None if irrelevant.

    `amount` is None for membership emails that state no price.
    """
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    domain = sender_domain(headers.get("from", ""))
    if skip_sender(domain):
        return None
    date = message_date(msg, headers)
    body = extract_body(msg["payload"])
    # Scan subject too — some vendors put the amount only in the subject line.
    blob = "\n".join((headers.get("subject", ""), msg.get("snippet", ""), body))
    amount = find_amount(blob)
    is_membership = bool(MEMBERSHIP_RE.search(blob)) and domain not in MEMBERSHIP_SKIP
    if amount is None and not is_membership:
        return None
    return domain, amount, date, is_membership


def add_month(d: datetime) -> datetime:
    """Return the date one calendar month later, clamped to month length."""
    month = d.month % 12 + 1
    year = d.year + (d.month // 12)
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def next_payment(last_seen: datetime) -> datetime:
    """Expected next charge: last seen + 1 month, rolled forward to the future."""
    nxt = add_month(last_seen)
    now = datetime.now(timezone.utc)
    while nxt <= now:
        nxt = add_month(nxt)
    return nxt


def day_distance(a: int, b: int) -> int:
    """Cyclic distance between two days-of-month, so the 1st and 31st are near."""
    diff = abs(a - b)
    return min(diff, 31 - diff)


def cluster_by_billing_day(dates):
    """Split a (domain, amount) group's dates into recurring-day clusters.

    A real subscription hits roughly the same day each month; a one-off charge
    lands on some other day and forms its own cluster. The first date in a
    cluster anchors its day.
    """
    clusters: list[list[datetime]] = []
    anchors: list[int] = []
    for d in sorted(dates):
        for i, anchor in enumerate(anchors):
            if day_distance(d.day, anchor) <= DAY_TOLERANCE:
                clusters[i].append(d)
                break
        else:
            clusters.append([d])
            anchors.append(d.day)
    return clusters


def detect_subscriptions(records):
    """Return [(domain, amount, months, last, next_date)], amount None = membership.

    Amount-based: the same (domain, amount) charged in 2+ distinct months on a
    consistent day. Membership: a domain with any auto-renewal email. Both must
    have charged within ACTIVE_DAYS; membership is dropped if the domain already
    appears with a dollar amount.
    """
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    cutoff = datetime.now(timezone.utc) - timedelta(days=ACTIVE_DAYS)

    amount_dates: dict[tuple[str, float], list[datetime]] = defaultdict(list)
    mem_months: dict[str, set[tuple[int, int]]] = defaultdict(set)
    mem_last: dict[str, datetime] = {}
    for domain, amount, date, is_membership in records:
        if amount is not None:
            amount_dates[(domain, round(amount, 2))].append(date)
        if is_membership:
            mem_months[domain].add((date.year, date.month))
            mem_last[domain] = max(date, mem_last.get(domain, epoch))

    subs = []
    priced_domains = set()
    for (domain, amount), dates in amount_dates.items():
        for cluster in cluster_by_billing_day(dates):
            months = {(d.year, d.month) for d in cluster}
            last = max(cluster)
            if len(months) >= 2 and last >= cutoff:
                subs.append((domain, amount, len(months), last, next_payment(last)))
                priced_domains.add(domain)
    for domain, months in mem_months.items():
        last = mem_last[domain]
        if domain not in priced_domains and last >= cutoff:
            subs.append((domain, None, len(months), last, next_payment(last)))

    subs.sort(key=lambda r: -(r[1] or 0))
    return subs


def find_card_warnings(svc):
    """Return the latest card / payment-method expiry warning per sender domain."""
    latest: dict[str, datetime] = {}
    for msg in fetch_messages(svc, CARD_QUERY):
        headers = {
            h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])
        }
        domain = sender_domain(headers.get("from", ""))
        if skip_sender(domain):
            continue
        date = message_date(msg, headers)
        if date > latest.get(domain, datetime.min.replace(tzinfo=timezone.utc)):
            latest[domain] = date
    return sorted(latest.items(), key=lambda kv: kv[1], reverse=True)


def subscriptions_embed(subs) -> dict:
    """Discord embed listing every active subscription (full-scan report)."""
    total = sum(amount for _, amount, _, _, _ in subs if amount is not None)
    lines = []
    for domain, amount, months, last, nxt in subs:
        if amount is None:
            amt = "`   —    `"
            meta = f"_(membership, last {last.date()}, next ~{nxt.date()})_"
        else:
            amt = f"`${amount:>7.2f}`"
            meta = f"_(seen {months} months, last {last.date()}, next ~{nxt.date()})_"
        lines.append(f"{amt}  {domain}  {meta}")
    return {
        "title": f"Active subscriptions ({len(subs)})",
        "description": "\n".join(lines)[:4000],
        "footer": {"text": f"Monthly-ish total: ${total:.2f}"},
        "color": 0x5865F2,
    }


def upcoming_embed(due, days: int) -> dict:
    """Discord embed listing subscription payments coming due within `days`."""
    today = datetime.now(timezone.utc).date()
    total = sum(amount for _, amount, _, _, _ in due if amount is not None)
    lines = []
    for domain, amount, _, _, nxt in due:
        amt = "`   —    `" if amount is None else f"`${amount:>7.2f}`"
        lines.append(f"{amt}  `{nxt.date()}` (in {(nxt.date() - today).days}d)  {domain}")
    return {
        "title": f"💸 Upcoming payments (next {days} days)",
        "description": "\n".join(lines)[:4000],
        "footer": {"text": f"Total due: ${total:.2f}"},
        "color": 0xFEE75C,
    }


def card_warning_embed(warnings) -> dict:
    """Discord embed listing card / payment-method expiry warnings."""
    wlines = [f"`{date.date()}`  {domain}" for domain, date in warnings]
    return {
        "title": f"⚠️ Card / payment-method warnings ({len(warnings)})",
        "description": "\n".join(wlines)[:4000],
        "color": 0xED4245,
    }


def post_to_discord(embeds, empty_message: str, webhook_url: str):
    """Post the given embeds to Discord, or `empty_message` if there are none."""
    payload = {"embeds": embeds} if embeds else {"content": empty_message}
    requests.post(webhook_url, json=payload, timeout=15).raise_for_status()


def collect(svc):
    """Run both Gmail scans and return (subscriptions, card_warnings)."""
    records = []
    for msg in fetch_messages(svc, GMAIL_QUERY):
        parsed = parse_invoice(msg)
        if parsed:
            records.append(parsed)
    print(f"Parsed {len(records)} invoice-like messages.")
    return detect_subscriptions(records), find_card_warnings(svc)


def run_scan(subs, warnings, webhook: str):
    """Full report: every active subscription, plus card warnings."""
    for domain, amount, months, last, nxt in subs:
        amt = f"${amount:>7.2f}" if amount is not None else "    —   "
        kind = "membership" if amount is None else f"{months} months"
        print(f"  {amt}  {domain}  ({kind}, last {last.date()}, next ~{nxt.date()})")
    for domain, date in warnings:
        print(f"  card warning: {domain}  ({date.date()})")
    embeds = []
    if subs:
        embeds.append(subscriptions_embed(subs))
    if warnings:
        embeds.append(card_warning_embed(warnings))
    post_to_discord(
        embeds,
        "No active subscriptions or card warnings in the last 12 months.",
        webhook,
    )


def run_upcoming(subs, warnings, days: int, webhook: str):
    """Reminder report: only subscriptions with a payment due within `days`."""
    horizon = datetime.now(timezone.utc) + timedelta(days=days)
    due = sorted((s for s in subs if s[4] <= horizon), key=lambda s: s[4])
    for domain, amount, _, _, nxt in due:
        amt = f"${amount:>7.2f}" if amount is not None else "    —   "
        print(f"  due {nxt.date()}  {amt}  {domain}")
    for domain, date in warnings:
        print(f"  card warning: {domain}  ({date.date()})")
    embeds = []
    if due:
        embeds.append(upcoming_embed(due, days))
    if warnings:
        embeds.append(card_warning_embed(warnings))
    post_to_discord(
        embeds, f"No subscription payments due in the next {days} days.", webhook
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode")
    modes.add_parser("scan", help="Full 12-month report of all active subscriptions.")
    up = modes.add_parser(
        "upcoming", help="Remind of subscription payments coming due soon."
    )
    up.add_argument(
        "--days",
        type=int,
        default=UPCOMING_DAYS,
        help=f"Look-ahead window in days (default {UPCOMING_DAYS}).",
    )
    args = parser.parse_args()

    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook:
        sys.exit("Set DISCORD_WEBHOOK_URL in .env. See README.md for setup.")
    svc = gmail_service()
    subs, warnings = collect(svc)
    if args.mode == "upcoming":
        run_upcoming(subs, warnings, args.days, webhook)
    else:
        run_scan(subs, warnings, webhook)
    print("Posted to Discord.")


if __name__ == "__main__":
    main()
