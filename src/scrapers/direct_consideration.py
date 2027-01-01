"""Direct Consideration newsletter (zero2sudo), read from the digest's own Gmail.

WHY EMAIL AND NOT THE WEBSITE

directconsideration.com answers automated requests with 403, so the public
archive is not a usable source. The newsletter arrives in the same Gmail
account the digest already sends from, so it is read over IMAP with the
credentials the workflow already has (GMAIL_USER / GMAIL_APP_PASSWORD) --
no new secret. Read-only: messages are fetched with BODY.PEEK and the
mailboxes are opened readonly, so nothing is marked read or moved.

WHAT IS TAKEN

Each issue has "Daily Drops" (roles: a heading, "Cohort: ...", a one-line
description, "[Apply to X ->](url)") and a "Watchlist" (programs and events).
Kept, per Toby (2026-12-31):
  * Daily Drops that are SWE-related INTERNSHIPS, from ANY company -- the
    curator's company pick is trusted, so these skip the tier list.
  * Watchlist programs that are SWE / quant related, labelled as programs.
New grad, PhD, PM, design and hardware roles are dropped.

Both mailboxes are searched -- All Mail and Trash -- because a newsletter
read and binned at lunch must still reach the 8 PM digest.
"""

from __future__ import annotations

import email
import imaplib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email import policy
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..models import Job

log = logging.getLogger(__name__)

SOURCE = "Direct Consideration"
CURATED_KEY = "curated"        # Job.extra flag: skip role/employer filters
KIND_KEY = "dc_kind"           # "role" | "program"
NOTE_KEY = "note"              # one line shown under the row in the email

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_SECTION = re.compile(r"^#\s+(.+?)\s*$")
_ITEM = re.compile(r"^#{2,3}\s+(.+?)\s*$")
_COHORT = re.compile(r"^cohort:\s*(.+?)\s*$", re.I)
_LINK = re.compile(r"\[([^\]]+?)\s*(?:→|->)\s*\]\((https?://[^)\s]+)\)")

# "Related to software engineering." Matched on title, then description --
# Akuna's "Quant Internship" only says "Quantitative Development" below it.
_SWE = re.compile(
    r"\b(software|swe|sde|sdet|developers?|programm(?:er|ing)|coding|"
    r"back[- ]?end|front[- ]?end|full[- ]?stack|"
    # Infrastructure only as the role, as in config relevance.require_titles:
    # "Infrastructure Security Intern" is a security job.
    r"infrastructure\s+(?:engineer\w*\s+)?(?:intern\w*|co-?op)|"
    r"platform engineer(?:ing)?|site reliability|sre|mobile|ios|android|"
    r"quant(?:itative)?\s+develop\w*|systems? development engineer)\b", re.I)
# Titles that name a different job, whatever the description says.
_NOT_SWE = re.compile(
    r"\b(product manage\w*|product design\w*|designer|ux|ui/ux|asic|fpga|"
    r"hardware|silicon|electrical|mechanical|marketing|sales|recruit\w*|"
    r"account(?:ing|ant)|finance|business analyst)\b", re.I)
# Programs/events: SWE or quant flavoured is enough.
_PROGRAM_OK = re.compile(
    r"\b(quant\w*|trading|computer science|c\+\+|python|hackathon|"
    r"engineering)\b", re.I)


# --------------------------------------------------------------------------
# Parsing (pure; tested against real issues)
# --------------------------------------------------------------------------

def clean_url(url: str) -> str:
    """Drop the newsletter's utm_ tags -- in the query AND, for Akuna, the path."""
    parts = urlsplit(url)
    path = "/".join(seg for seg in parts.path.split("/") if not seg.startswith("utm_"))
    if parts.path.endswith("/") and not path.endswith("/"):
        path += "/"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if not k.lower().startswith("utm_")])
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def parse_issue(text: str) -> list[dict]:
    """Every item in one issue's plain-text body, unfiltered.

    Returns dicts: section, title, cohort, description, link_text, url.
    """
    items: list[dict] = []
    section = ""
    current: dict | None = None

    def close():
        nonlocal current
        if current and current.get("url"):
            current["description"] = " ".join(current["description"]).strip()
            items.append(current)
        current = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line or set(line) <= set("-—_"):
            continue
        sec = _SECTION.match(line)
        if sec:
            close()
            section = sec.group(1).strip().lower()
            continue
        item = _ITEM.match(line)
        if item:
            close()
            current = {"section": section, "title": item.group(1).strip(), "cohort": "",
                       "description": [], "link_text": "", "url": ""}
            continue
        if current is None:
            continue
        cohort = _COHORT.match(line)
        if cohort:
            current["cohort"] = cohort.group(1)
            continue
        link = _LINK.search(line)
        if link:
            current["link_text"] = link.group(1).strip()
            current["url"] = link.group(2)
            close()
            continue
        current["description"].append(line.replace("**", ""))
    close()
    return items


def _company(item: dict) -> str:
    text = item["link_text"]
    m = re.match(r"apply (?:to|at)\s+(.+)$", text, re.I)
    if m:
        return m.group(1).strip()
    if ":" in item["title"]:
        return item["title"].split(":", 1)[0].strip()
    return item["title"].split()[0] if item["title"] else ""


def to_job(item: dict) -> Job | None:
    """The Job for an item worth sending, or None when the rules drop it."""
    title, desc, cohort = item["title"], item["description"], item["cohort"]
    is_program = "watchlist" in item["section"] or \
        not re.match(r"apply\b", item["link_text"], re.I)

    if _NOT_SWE.search(title):
        return None
    if is_program:
        if not (_SWE.search(title) or _SWE.search(desc) or _PROGRAM_OK.search(f"{title} {desc}")):
            return None
    else:
        if "daily drops" not in item["section"] and item["section"]:
            return None
        level = cohort or title
        if not re.search(r"\bintern", level, re.I) or re.search(r"\bph\.?d\b", level, re.I):
            return None
        if not (_SWE.search(title) or _SWE.search(desc)):
            return None

    note = desc
    if cohort:
        note = f"{cohort} · {desc}" if desc else cohort
    return Job(
        company=_company(item),
        title=f"[Program] {title}" if is_program else title,
        apply_url=clean_url(item["url"]),
        source=SOURCE,
        extra={CURATED_KEY: True, KIND_KEY: "program" if is_program else "role",
               NOTE_KEY: note[:300]},
    )


def jobs_from_issue(text: str) -> list[Job]:
    return [j for j in (to_job(i) for i in parse_issue(text)) if j]


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def _imap_date(when: datetime) -> str:
    return f"{when.day:02d}-{_MONTHS[when.month - 1]}-{when.year}"


def fetch(session, cfg: dict) -> list[Job]:
    user = os.environ.get("GMAIL_USER", "").strip()
    password = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    if not (user and password):
        raise RuntimeError("GMAIL_USER / GMAIL_APP_PASSWORD not set - cannot read the newsletter")

    sender = cfg.get("sender", "hello@email.directconsideration.com")
    since = _imap_date(datetime.now(timezone.utc) - timedelta(days=int(cfg.get("lookback_days", 7))))
    mailboxes = cfg.get("mailboxes") or ["[Gmail]/All Mail", "[Gmail]/Trash"]

    issues: dict[str, tuple[str, str]] = {}   # Message-ID -> (subject, text)
    imap = imaplib.IMAP4_SSL(cfg.get("host", "imap.gmail.com"), 993, timeout=30)
    try:
        imap.login(user, password)
        for box in mailboxes:
            status, _ = imap.select(f'"{box}"', readonly=True)
            if status != "OK":
                log.warning("%s: cannot open mailbox %s", SOURCE, box)
                continue
            status, data = imap.search(None, "FROM", f'"{sender}"', "SINCE", since)
            if status != "OK":
                continue
            for num in data[0].split():
                status, parts = imap.fetch(num, "(BODY.PEEK[])")
                if status != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                msg = email.message_from_bytes(parts[0][1], policy=policy.default)
                subject = str(msg.get("subject", ""))
                # Login codes and other mail from the same sender are not issues.
                if "direct consideration #" not in subject.lower():
                    continue
                body = msg.get_body(preferencelist=("plain",))
                if body is None:
                    log.warning("%s: %s has no plain-text part; skipped", SOURCE, subject)
                    continue
                issues[str(msg.get("message-id", subject))] = (subject, body.get_content())
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    jobs: list[Job] = []
    for subject, text in issues.values():
        found = jobs_from_issue(text)
        log.info("%s: %s -> %d item(s) kept", SOURCE, subject, len(found))
        jobs.extend(found)
    log.info("%s: %d issue(s) in the last %s days, %d item(s)", SOURCE, len(issues),
             cfg.get("lookback_days", 7), len(jobs))
    return jobs
