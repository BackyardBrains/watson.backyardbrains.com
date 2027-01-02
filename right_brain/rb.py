#!/usr/bin/env python3
"""
rb: the only tool the right brain may run.

The right brain is a headless Claude session that reads Greg's mail, calendar
and Watson, and keeps Today and his task list true. It reads untrusted text
(email), so it gets no shell: its one permitted command is this program, and
this program can only do what is listed below. It cannot send email, run other
commands, or change a project's lifecycle. The only files it shows are the words
Greg typed in his Claude and Codex chats on this server (`chats`), with
passwords and keys masked.

Reads:   today, tasks, task, projects, project, brief, search, capture,
         mail-search, mail-thread, mail-drafts, outbox, calendar, chats
Writes:  task-new, task-update, answer, note, project-status, mail-draft,
         share, dashboard

Set RB_DRY_RUN=1 to make every write print what it would do and change nothing.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from html import unescape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

WATSON_URL = os.environ.get("RB_WATSON_URL", "http://127.0.0.1:8080")
MEMORY_URL = os.environ.get("RB_MEMORY_URL", "http://127.0.0.1:8002")
WATSON_ENV = Path(os.environ.get("RB_WATSON_ENV", "/var/www/watson.backyardbrains.com/.env"))
MEMORY_CLIENT_DIR = os.environ.get("RB_MEMORY_CLIENT_DIR", "/root/.local/share/byb-memory")
SHARE_ROOT = os.environ.get("RB_SHARE_ROOT", "/var/www/share.backyardbrains.com")
RUN_LOG = os.environ.get("RB_RUN_LOG", "")
# Every draft rb saved, so it can improve its own drafts and never touch Greg's.
DRAFT_LOG = os.environ.get("RB_DRAFT_LOG", "/var/lib/byb/right-brain/drafts.jsonl")
DRY_RUN = os.environ.get("RB_DRY_RUN", "") not in ("", "0", "false", "no")
SOURCE = "server-claude"
ACTOR = "right-brain (server Claude)"
DASHBOARD_SOURCE_REF = "server-claude:right-brain"
GREG_ADDRESS = "gagegreg@backyardbrains.com"
MAX_OUTPUT_CHARS = 14000
MAX_OUTBOX_CHARS = 26000
MAX_CHATS_CHARS = 26000
CLAUDE_CHATS = Path(os.environ.get("RB_CLAUDE_CHATS", "/root/.claude/projects"))
CODEX_CHATS = Path(os.environ.get("RB_CODEX_CHATS", "/root/.codex/sessions"))
DETROIT = ZoneInfo("America/Detroit")
MAX_RED_ITEMS = 3
TASK_STATUSES = {"open", "in_progress", "blocked", "done", "dropped"}
ANSWERS = {"done", "snoozed", "reopen"}

SIGNATURE_TEXT = """--
Gregory Gage, Ph.D.
Backyard Brains, Inc.
gagegreg@backyardbrains.com
mob: +1 (734) 968-7570
MIT Press book: How Your Brain Works (2022)
<https://mitpress.mit.edu/9780262544382/how-your-brain-works>
Human TED talk: https://www.youtube.com/watch?v=rSQNi5sAwuc
Plant TED talk: http://go.ted.com/greggage
Cockroach TED talk: https://www.ted.com/talks/the_cockroach_beatbox
Neuroscience for Everyone!"""

SIGNATURE_HTML = (
    '<span class="gmail_signature_prefix">-- </span><br><div dir="ltr" class="gmail_signature"><div dir="ltr">'
    "<div>Gregory Gage, Ph.D.</div><div>Backyard Brains, Inc.</div>"
    '<div><a href="mailto:gagegreg@backyardbrains.com" target="_blank">gagegreg@backyardbrains.com</a></div>'
    "<div>mob: +1 (734) 968-7570</div>"
    '<div><b>MIT Press </b>book:  <a href="https://mitpress.mit.edu/9780262544382/how-your-brain-works" target="_blank">How Your Brain Works (2022)</a></div>'
    '<div><div>Human <b style="color:rgb(255,0,0);font-size:12.8px">TED</b> talk: <a href="https://www.youtube.com/watch?v=rSQNi5sAwuc" target="_blank">https://www.youtube.com/watch?v=rSQNi5sAwuc</a></div>'
    '<div>Plant <b style="font-size:12.8px;color:rgb(255,0,0)">TED</b> talk: <a href="http://go.ted.com/greggage" target="_blank">http://go.ted.com/greggage</a> </div>'
    '<div>Cockroach <b style="font-size:12.8px;color:rgb(255,0,0)">TED</b> talk: <a href="https://www.ted.com/talks/the_cockroach_beatbox" target="_blank">https://www.ted.com/talks/the_cockroach_beatbox</a> </div></div>'
    '<div><span style="font-size:12.8px">Neuroscience for Everyone!</span><br></div>'
    '<div><img src="https://cdn.shopify.com/s/files/1/0613/9684/4785/files/email-cockroach.gif?v=1738206608"></div></div></div>'
)


class RbError(Exception):
    pass


# ----------------------------------------------------------------- plumbing

def _env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _watson_secret() -> str:
    secret = os.environ.get("RB_WATSON_SECRET") or _env_file(WATSON_ENV).get("API_SECRET")
    if not secret:
        raise RbError("Watson secret is not configured")
    return secret


def _memory_key() -> str:
    if os.environ.get("RB_MEMORY_KEY"):
        return os.environ["RB_MEMORY_KEY"]
    sys.path.insert(0, MEMORY_CLIENT_DIR)
    try:
        import watson_memory  # type: ignore
    except ImportError as exc:
        raise RbError("Memory credential is not configured") from exc
    key = watson_memory.credentials()
    if not key:
        raise RbError("Memory credential is not configured")
    return key


def _http(method: str, url: str, headers: dict[str, str], body: Any = None, timeout: int = 90) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RbError(f"{method} {urllib.parse.urlsplit(url).path} failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RbError(f"{method} {urllib.parse.urlsplit(url).path} could not be reached: {exc.reason}") from exc


def watson(path: str, method: str = "GET", body: Any = None, **query: Any) -> Any:
    params = {key: value for key, value in query.items() if value is not None}
    params["secret"] = _watson_secret()
    return _http(method, f"{WATSON_URL}{path}?{urllib.parse.urlencode(params)}", {}, body)


def memory(path: str, method: str = "GET", body: Any = None, **query: Any) -> Any:
    params = {key: value for key, value in query.items() if value is not None}
    url = f"{MEMORY_URL}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    return _http(method, url, {"X-API-Key": _memory_key()}, body)


def gws(*args: str, params: dict | None = None, body: dict | None = None) -> Any:
    command = ["gws", *args]
    if params is not None:
        command += ["--params", json.dumps(params)]
    if body is not None:
        command += ["--json", json.dumps(body)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": "/root"})
    output = result.stdout
    start = min([i for i in (output.find("{"), output.find("[")) if i >= 0], default=-1)
    if result.returncode != 0 or start < 0:
        raise RbError(f"gws {' '.join(args[:4])} failed: {(result.stderr or output).strip()[:300]}")
    return json.loads(output[start:])


def log(verb: str, detail: dict[str, Any]) -> None:
    if not RUN_LOG:
        return
    with open(RUN_LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "verb": verb, "dry_run": DRY_RUN, **detail}, default=str) + "\n")


def emit(value: Any, limit: int = MAX_OUTPUT_CHARS) -> None:
    text = value if isinstance(value, str) else json.dumps(value, indent=1, default=str, ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + f"\n… cut at {limit} characters; narrow the request."
    print(text)


def stdin_text() -> str:
    if sys.stdin.isatty():
        return ""
    try:
        info = os.fstat(sys.stdin.fileno())
    except (OSError, ValueError):
        info = None
    if info and not stat.S_ISFIFO(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 0):
        # `rb note < /some/file` would copy a file from this server into a note
        # or a draft. Text comes from a heredoc or a pipe, never from a file.
        raise RbError("text must come from a heredoc, not from a file")
    return sys.stdin.read().strip()


def first_line(text: str, limit: int = 150) -> str:
    line = next((part.strip() for part in str(text or "").splitlines() if part.strip()), "")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def valid_date(value: str) -> str:
    return date.fromisoformat(value).isoformat()


# -------------------------------------------------------------------- reads

def cmd_today(args: argparse.Namespace) -> None:
    data = watson("/current-priorities")
    emit({
        "headline": (data.get("headline") or {}).get("title"),
        "packet": data.get("today_packet"),
        "red_now": [{k: row.get(k) for k in ("action", "project", "task_id", "task_key", "description", "evidence", "reason")} for row in data.get("recommended_now", [])],
        "hidden_now": data.get("hidden_now", []),
    })


def _task_line(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": task.get("id"),
        "status": task.get("status"),
        "due": str(task.get("dueDate") or task.get("due_date") or "")[:10] or None,
        "owner": task.get("owner") or "greg",
        "project": str(task.get("partOf") or "").replace("byb:project/", "") or None,
        "task": first_line(task.get("description")),
    }


def cmd_tasks(args: argparse.Namespace) -> None:
    tasks = watson("/tasks", include_complete="false", limit=200, project=args.project)["tasks"]
    parked = [task for task in tasks if str(task.get("status")) in {"deferred", "snoozed"}]
    if not args.all:
        tasks = [task for task in tasks if task not in parked]
    if args.owner:
        tasks = [task for task in tasks if (task.get("owner") or "greg").lower() == args.owner]
    if args.due_within is not None:
        horizon = (date.today() + timedelta(days=args.due_within)).isoformat()
        tasks = [task for task in tasks if str(task.get("dueDate") or "")[:10] and str(task.get("dueDate"))[:10] <= horizon]
    lines = [f"{len(tasks)} open tasks" + ("" if args.all else f" ({len(parked)} deferred or snoozed ones hidden; --all shows them)"),
             "id | status | due | owner | project | task"]
    for row in (_task_line(task) for task in tasks):
        lines.append(f"{row['id']} | {row['status']} | {row['due'] or '-'} | {row['owner']} | {row['project'] or '-'} | {row['task'][:110]}")
    emit("\n".join(lines))


def cmd_task(args: argparse.Namespace) -> None:
    emit(memory(f"/v1/tasks/{int(args.id)}"))


def cmd_projects(args: argparse.Namespace) -> None:
    rows = memory("/v1/projects")
    emit([{k: (str(row.get(k))[:260] if k == "status" else row.get(k)) for k in ("slug", "title", "priority", "waiting_on", "last_activity_at", "status")} for row in rows])


def cmd_project(args: argparse.Namespace) -> None:
    emit(memory(f"/v1/projects/{args.slug}"))


def cmd_brief(args: argparse.Namespace) -> None:
    emit(memory("/v1/brief", q=args.question, project_slug=args.project, client="right-brain"))


def cmd_search(args: argparse.Namespace) -> None:
    rows = memory("/v1/search", q=args.query, limit=min(args.limit, 25), project_slug=args.project)
    emit([{"capture_id": row.get("capture_id"), "created_at": str(row.get("created_at"))[:16], "source": row.get("source"),
           "text": (row.get("content") or row.get("raw_content") or "")[:args.chars]} for row in rows])


def cmd_capture(args: argparse.Namespace) -> None:
    row = memory(f"/v1/captures/{int(args.id)}")
    emit({k: row.get(k) for k in ("capture_id", "created_at", "source", "project_slug", "memory_status", "raw_content")})


def _headers(message: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in (message.get("payload") or {}).get("headers", [])}


def _part_text(payload: dict[str, Any], mime: str) -> str:
    if payload.get("mimeType") == mime and (payload.get("body") or {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"] + "==").decode("utf-8", "replace")
    for part in payload.get("parts") or []:
        text = _part_text(part, mime)
        if text.strip():
            return text
    return ""


def _html_text(html: str) -> str:
    """Readable text from an HTML email, with quoted history marked by >."""
    html = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", html)
    html = re.sub(r"(?i)<blockquote\b[^>]*>", "\n> ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h[1-6]|blockquote)>", "\n", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html)).replace("\xa0", " ")
    return re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def _plain_body(payload: dict[str, Any]) -> str:
    """The message as text. Some mail (often from phones) has only an HTML part."""
    text = _part_text(payload, "text/plain")
    return text if text.strip() else _html_text(_part_text(payload, "text/html"))


def cmd_mail_search(args: argparse.Namespace) -> None:
    listing = gws("gmail", "users", "threads", "list", params={"userId": "me", "q": args.query, "maxResults": min(args.max, 20)})
    threads = []
    for item in listing.get("threads", []):
        thread = gws("gmail", "users", "threads", "get", params={"userId": "me", "id": item["id"], "format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
        messages = thread.get("messages", [])
        last = _headers(messages[-1]) if messages else {}
        threads.append({"thread_id": item["id"], "messages": len(messages), "subject": last.get("subject"), "last_from": last.get("from"),
                        "last_date": last.get("date"), "last_is_sent_by_greg": "SENT" in (messages[-1].get("labelIds") or []) if messages else None,
                        "snippet": (item.get("snippet") or "")[:160]})
    emit({"query": args.query, "threads": threads})


def cmd_mail_thread(args: argparse.Namespace) -> None:
    thread = gws("gmail", "users", "threads", "get", params={"userId": "me", "id": args.id, "format": "full"})
    messages = []
    for message in thread.get("messages", []):
        headers = _headers(message)
        body = re.sub(r"\n(?:>.*\n?)+", "\n[quoted text cut]\n", _plain_body(message.get("payload") or {}))
        messages.append({"message_id": message.get("id"), "from": headers.get("from"), "to": headers.get("to"), "date": headers.get("date"),
                         "subject": headers.get("subject"), "sent_by_greg": "SENT" in (message.get("labelIds") or []),
                         "draft": "DRAFT" in (message.get("labelIds") or []), "body": body.strip()[:args.chars]})
    emit({"thread_id": args.id, "messages": messages})


def cmd_mail_drafts(args: argparse.Namespace) -> None:
    listing = gws("gmail", "users", "drafts", "list", params={"userId": "me", "maxResults": min(args.max, 25)})
    drafts = []
    for item in listing.get("drafts", []):
        draft = gws("gmail", "users", "drafts", "get", params={"userId": "me", "id": item["id"], "format": "metadata"})
        headers = _headers(draft.get("message") or {})
        internal = (draft.get("message") or {}).get("internalDate")
        drafts.append({"draft_id": item["id"], "thread_id": (draft.get("message") or {}).get("threadId"), "to": headers.get("to"), "cc": headers.get("cc"), "subject": headers.get("subject"),
                       "saved": datetime.fromtimestamp(int(internal) / 1000, timezone.utc).isoformat(timespec="minutes") if internal else None})
    emit({"drafts": drafts})


QUOTE_STARTS = re.compile(r"\n\s*On [^\n]{8,160}(?:\n[^\n]{0,120})?wrote:|\n-{5,} ?Forwarded message|\n>|\n-- ?\n|\n\s*Gregory Gage, Ph\.D\.|\nSent from my |\n\s*\*?From:\*? [^\n]+\n\s*\*?(?:Sent|Date):")
PROMISE = re.compile(r"\b(?:I['’]ll|Ill|I will|[Ww]e['’]ll|[Ww]e will|I['’]?m going to|I can (?:send|get|have)|[Ll]et me (?:check|get|look|ask|see|talk|find))\b")
BOUNCE = re.compile(r"mailer-daemon|postmaster@", re.I)
ROBOT = re.compile(r"no-?reply|do-?not-?reply|unsubscribe|notifications?@|mailer-daemon|@calendar-server|bounce", re.I)


def _own_words(message: dict[str, Any]) -> str:
    """What the sender typed in this message: no quoted history, no signature."""
    body = "\n" + _plain_body(message.get("payload") or {}).replace("\r", "")
    text = QUOTE_STARTS.split(body, maxsplit=1)[0]
    return " ".join(text.split())


def _sentences(text: str, wanted: re.Pattern[str], limit: int = 2) -> list[str]:
    found = [part.strip() for part in re.split(r"(?<=[.?!])\s+", re.sub(r"https?://\S+", "[link]", text)) if wanted.search(part)]
    return [part if len(part) <= 200 else part[:199] + "…" for part in found[:limit]]


def _sent_at(message: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(int(message.get("internalDate") or 0) / 1000, DETROIT)


def _day(moment: datetime) -> str:
    return f"{moment:%a %b} {moment.day}"


def _people(value: str | None) -> list[tuple[str, str]]:
    return [(name or address, address.lower()) for name, address in getaddresses([value or ""]) if address]


def read_outbox(threads: list[dict[str, Any]], now: datetime, days: int) -> dict[str, list[str]]:
    """Sort Greg's recent conversations by who has to move next.

    unanswered: he asked something and nobody has written since.
    owed:       somebody asked him something after his last message.
    promises:   he said he would do something; whether he did needs a look.
    bounced:    his message never arrived.
    """
    out: dict[str, list[tuple[datetime, str]]] = {"bounced": [], "unanswered": [], "owed": [], "promises": []}
    since = now - timedelta(days=days)
    for thread in threads:
        messages = sorted((m for m in thread.get("messages", []) if "DRAFT" not in (m.get("labelIds") or [])), key=_sent_at)
        mine = [m for m in messages if "SENT" in (m.get("labelIds") or [])]
        if not mine:
            continue
        last, headers = messages[-1], _headers(messages[-1])
        others = [name for m in mine for name, address in _people(_headers(m).get("to")) if address != GREG_ADDRESS and not ROBOT.search(address)]
        if not others:
            continue
        subject = (headers.get("subject") or "(no subject)")[:90]
        when, age = _sent_at(last), (now - _sent_at(last)).days
        bounces = [m for m in messages if BOUNCE.search(_headers(m).get("from") or "")]
        if bounces and _sent_at(bounces[-1]) >= _sent_at(mine[-1]):
            to = ", ".join(address for _, address in _people(_headers(mine[-1]).get("to")))[:80]
            sent_as = (_headers(mine[-1]).get("subject") or "(no subject)")[:90]
            out["bounced"].append((when, f"{_day(when)} ({age} days) | {to} | {sent_as} | thread {thread['id']} | said: {_own_words(mine[-1])[:160]}"))
        if last is mine[-1]:
            asks = _sentences(_own_words(last), re.compile(r"\?"))
            if asks and age >= 2:
                to = ", ".join(name for name, _ in _people(headers.get("to")))[:80]
                out["unanswered"].append((when, f"{_day(when)} ({age} days) | {to} | {subject} | thread {thread['id']} | asked: {' / '.join(asks)}"))
        elif not ROBOT.search(headers.get("from") or ""):
            asks = _sentences(_own_words(last), re.compile(r"\?"))
            if asks:
                sender = next((name for name, _ in _people(headers.get("from"))), "?")
                out["owed"].append((when, f"{_day(when)} ({age} days) | {sender} | {subject} | thread {thread['id']} | asks: {' / '.join(asks)}"))
        for message in mine:
            sent = _sent_at(message)
            said = _sentences(_own_words(message), PROMISE) if sent >= since else []
            if said:
                later = sum(1 for other in mine if _sent_at(other) > sent)
                out["promises"].append((sent, f"{_day(sent)} | to {others[0]} | {subject} | thread {thread['id']} | he wrote {later} more time(s) after | said: {' / '.join(said)}"))
    return {key: [line for _, line in sorted(rows, key=lambda row: row[0], reverse=True)] for key, rows in out.items()}


def _draft_readers(headers: dict[str, str]) -> str:
    """Everyone a draft goes to. Without the cc line it looks as if somebody was left out."""
    return (headers.get("to") or "NO RECIPIENT") + (f", cc {headers['cc']}" if headers.get("cc") else "")


def cmd_outbox(args: argparse.Namespace) -> None:
    days = max(1, min(args.days, 35))
    now = datetime.now(DETROIT)
    ids: list[str] = []
    token = None
    while len(ids) < 300:
        page = gws("gmail", "users", "threads", "list", params={"userId": "me", "q": f"in:sent newer_than:{days}d", "maxResults": 100, **({"pageToken": token} if token else {})})
        ids += [item["id"] for item in page.get("threads", [])]
        token = page.get("nextPageToken")
        if not token:
            break
    drafts = gws("gmail", "users", "drafts", "list", params={"userId": "me", "maxResults": 50}).get("drafts", [])

    def fetch(call: tuple[str, str]) -> dict[str, Any] | None:
        try:
            return gws("gmail", "users", call[0], "get", params={"userId": "me", "id": call[1], "format": "full"})
        except (RbError, ValueError, subprocess.TimeoutExpired):
            return None

    with ThreadPoolExecutor(8) as pool:
        fetched = list(pool.map(fetch, [("threads", i) for i in ids] + [("drafts", d["id"]) for d in drafts]))
    unread = sum(1 for item in fetched if item is None)
    found = read_outbox([item for item in fetched[: len(ids)] if item], now, days)
    own = _own_drafts()
    lines = [f"OUTBOX, last {days} days: {len(ids)} threads read, {len(drafts)} drafts."]
    if unread:
        lines.append(f"Could not read {unread} of them; say so in the note.")
    lines.append("\nUNSENT DRAFTS (saved | to and cc | subject | draft id | whose | first words)")
    for item in sorted((d for d in fetched[len(ids):] if d), key=lambda d: _sent_at(d["message"])):
        message = item["message"]
        headers, saved = _headers(message), _sent_at(message)
        whose = "yours, unchanged" if own.get(item["id"], {}).get("message_id") == message.get("id") else "not yours to change"
        lines.append(f"{_day(saved)} ({(now - saved).days} days) | {_draft_readers(headers)} | {(headers.get('subject') or '(no subject)')[:90]} | {item['id']} | {whose} | {_own_words(message)[:200] or 'EMPTY'}")
    for key, title in (("bounced", "NEVER ARRIVED (it bounced; see if he sent it again elsewhere)"),
                       ("unanswered", "HE ASKED, NOBODY ANSWERED IN THE THREAD (they may have answered elsewhere: check)"),
                       ("owed", "SOMEBODY ASKED HIM LAST"), ("promises", "HE SAID HE WOULD (check whether it happened)")):
        lines += [f"\n{title}: {len(found[key])}", *found[key]]
    emit("\n".join(lines), MAX_OUTBOX_CHARS)


def cmd_calendar(args: argparse.Namespace) -> None:
    start = datetime.now(timezone.utc)
    events = gws("calendar", "events", "list", params={"calendarId": "primary", "timeMin": start.isoformat(timespec="seconds"),
                 "timeMax": (start + timedelta(days=min(args.days, 31))).isoformat(timespec="seconds"), "singleEvents": True, "orderBy": "startTime", "maxResults": 80})
    emit([{"when": (event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date"), "what": event.get("summary"),
           "where": event.get("location"), "with": [a.get("email") for a in event.get("attendees") or [] if not a.get("self")][:6],
           "notes": (event.get("description") or "")[:200]} for event in events.get("items", [])])


# He sometimes pastes a key or a password into a chat. Mask anything that could be one.
SECRET_WORD = re.compile(r"(?i)\b(pass(?:word|code|phrase)?|pwd?|pin|secret|token|api[ _-]?key|code)\b(\s*(?:is|=|:)\s*|\s+(?=\S*\d))\S+")
SECRET_RUN = re.compile(r"(?=[\w+/=.~-]*\d)(?=[\w+/=.~-]*[A-Za-z])[\w+/=.~-]{20,}")
SECRET_KEY = re.compile(r"\b(?:sk|pk|rk|gh[opsu]|xox[a-z]|shp[a-z]{2}|ops|AKIA|AIza|eyJ)[-_A-Za-z0-9]{6,}")


def mask_secrets(text: str) -> str:
    text = SECRET_WORD.sub(lambda m: f"{m.group(1)} [masked]", text)
    return SECRET_RUN.sub("[masked]", SECRET_KEY.sub("[masked]", text))


def _typed(text: str) -> str:
    """What Greg typed in one chat message, or "" when a program wrote it."""
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()
    if text.startswith("# Files mentioned by the user:"):
        text = text.partition("My request for Codex:")[2].strip()
    if len(text) < 3 or text.startswith(("<", "# AGENTS.md", "[Request interrupted", "This session is being continued", "Caveat:", "Stop hook feedback")):
        return ""
    return text


def _chat_messages(path: Path) -> list[tuple[str, str]]:
    """(time, words) for everything Greg typed in one Claude or Codex chat log."""
    found: list[tuple[str, str]] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"user"' not in line and '"session_meta"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            payload = row.get("payload") or {}
            if row.get("type") == "session_meta":
                # Helpers and scripted runs have prompts written by an assistant.
                if not isinstance(payload.get("source"), str) or payload["source"] == "exec":
                    return []
                continue
            if row.get("type") == "user" and not row.get("isMeta") and not row.get("isSidechain"):
                content = (row.get("message") or {}).get("content", "")
            elif payload.get("type") == "message" and payload.get("role") == "user":
                content = payload.get("content", "")
            else:
                continue
            if isinstance(content, list):
                content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") in ("text", "input_text"))
            words = _typed(str(content))
            if words and all(words != earlier for _, earlier in found):
                found.append((str(row.get("timestamp", "")), words))
    return found


def cmd_chats(args: argparse.Namespace) -> None:
    days = max(1, min(args.days, 14))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    logs = [("Claude", path) for path in CLAUDE_CHATS.glob("*/*.jsonl") if path.parent.name in ("-workspace-app", "-root")]
    logs += [("Codex", path) for path in CODEX_CHATS.glob("**/*.jsonl")]
    chats, unread = [], 0
    for app, path in logs:
        try:
            if path.stat().st_mtime < since.timestamp():
                continue
            messages = _chat_messages(path)
        except OSError:
            unread += 1
            continue
        recent = [m for m in messages if m[0][:19] >= since.strftime("%Y-%m-%dT%H:%M:%S")]
        if recent:
            chats.append((recent[-1][0], app, path.stem[-12:] if app == "Codex" else path.stem[:8], messages[0][1], [m for m in recent if m is not messages[0]]))
    chats.sort(reverse=True)
    lines = [f"CHATS, last {days} days: {len(chats)} chats, {sum(len(c[4]) for c in chats)} messages after the first. Newest first. Greg's words only, each cut short."]
    if unread:
        lines.append(f"Could not read {unread} chat logs; say so in the note.")
    short = lambda text, limit: re.sub(r"\s+", " ", mask_secrets(text))[:limit]
    for _, app, name, opener, later in chats:
        lines.append(f"\n{app} {name} opened with: {short(opener, 200)}")
        lines += [f"- {_day(datetime.fromisoformat(at.replace('Z', '+00:00')).astimezone(DETROIT))}: {short(words, 260)}" for at, words in later]
    emit("\n".join(lines), MAX_CHATS_CHARS)


# ------------------------------------------------------------------- writes

def _project_id(slug: str | None) -> int | None:
    if not slug or slug == "none":
        return None
    return memory(f"/v1/projects/{slug}")["id"]


def cmd_task_new(args: argparse.Namespace) -> None:
    text = stdin_text()
    if not text:
        raise RbError("put the task text on stdin")
    description = text if args.owner == "greg" else f"{text}\n\nOwner: {args.owner}"
    body = {"description": description, "status": "To Do", "project_id": _project_id(args.project), "due_date": valid_date(args.due) if args.due else None}
    log("task-new", {"project": args.project, "due": args.due, "owner": args.owner, "task": first_line(text), "why": args.why})
    if DRY_RUN:
        return emit({"dry_run": True, "would_create": body})
    created = memory("/v1/tasks", method="POST", body=body)
    emit({"created_task": created.get("id"), "task": first_line(text)})


def cmd_task_update(args: argparse.Namespace) -> None:
    patch: dict[str, Any] = {}
    if args.status:
        patch["status"] = args.status
    if args.due:
        patch["due_date"] = None if args.due == "none" else valid_date(args.due)
    if args.project:
        patch["project_slug"] = None if args.project == "none" else args.project
    if args.snooze:
        patch.update(attention_state="snoozed", snooze_until=valid_date(args.snooze), attention_reason=args.why)
    if args.defer:
        patch.update(attention_state="deferred", attention_reason=args.why)
    if args.text:
        text = stdin_text()
        if not text:
            raise RbError("--text needs the new task text on stdin")
        patch["description"] = text
    if not patch:
        raise RbError("nothing to change")
    log("task-update", {"task": args.id, "patch": {k: (first_line(v) if k == "description" else v) for k, v in patch.items()}, "why": args.why})
    if DRY_RUN:
        return emit({"dry_run": True, "task": args.id, "would_patch": patch})
    updated = memory(f"/v1/tasks/{int(args.id)}", method="PATCH", body=patch)
    emit({"task": updated.get("id"), "status": updated.get("status"), "due": str(updated.get("due_date"))[:10], "attention": updated.get("attention_state")})


def cmd_answer(args: argparse.Namespace) -> None:
    body = {"id": args.item, "disposition": args.disposition, "note": args.why, "reason": args.why, "snooze_until": valid_date(args.until) if args.until else None,
            "actor": ACTOR, "source": "right-brain", "todo": {"title": args.title, "project": args.project}}
    log("answer", {"item": args.item, "disposition": args.disposition, "why": args.why})
    if DRY_RUN:
        return emit({"dry_run": True, "would_answer": body})
    result = watson("/playground/task-feedback", method="POST", body=body)
    emit({"ok": result.get("ok"), "task_key": result.get("task_key"), "memory_task": result.get("memory_task")})


def cmd_note(args: argparse.Namespace) -> None:
    text = stdin_text()
    if not text:
        raise RbError("put the note on stdin")
    if re.search(r"coach:watson|\[(standing-rules|memory-protocol|greg-vocabulary)\]", text, re.I):
        # These tags mark Greg's standing rules for every assistant. Only his
        # own corrections belong there; a routine never writes one.
        raise RbError("a routine note must not carry a standing-rule tag")
    if args.project and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.project):
        raise RbError("--project takes a project slug")
    # Saved as plain knowledge whatever the text says: Memory would otherwise
    # read tags in the text and could file the note as a rule.
    body = {"raw_content": text, "source": SOURCE, "memory_visibility": "knowledge"}
    if args.project:
        body["project_slug"] = args.project
    log("note", {"project": args.project, "note": first_line(text)})
    if DRY_RUN:
        return emit({"dry_run": True, "would_capture": {**body, "raw_content": body["raw_content"][:400]}})
    saved = memory("/v1/captures", method="POST", body=body)
    capture_id = saved.get("capture_id") or saved.get("id")
    check = memory(f"/v1/captures/{capture_id}")
    emit({"capture_id": capture_id, "verified": check.get("raw_content") == body["raw_content"]})


def cmd_project_status(args: argparse.Namespace) -> None:
    text = stdin_text()
    if not text:
        raise RbError("put the new status text on stdin")
    patch: dict[str, Any] = {"status": text, "last_activity_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "revision_reason": args.why, "revision_actor": "server-claude:right-brain"}
    if args.waiting_on is not None:
        patch["waiting_on"] = args.waiting_on or None
    log("project-status", {"project": args.slug, "status": first_line(text), "why": args.why})
    if DRY_RUN:
        return emit({"dry_run": True, "project": args.slug, "would_patch": patch})
    updated = memory(f"/v1/projects/{args.slug}", method="PATCH", body=patch)
    emit({"project": updated.get("slug"), "lifecycle_state": updated.get("lifecycle_state"), "warnings": updated.get("warnings")})


def _own_drafts() -> dict[str, dict[str, Any]]:
    """The newest record of each draft rb saved, by draft id."""
    try:
        lines = Path(DRAFT_LOG).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    return {row["draft_id"]: row for row in (json.loads(line) for line in lines if line.strip())}


def _record_draft(row: dict[str, Any]) -> None:
    path = Path(DRAFT_LOG)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **row}, ensure_ascii=False) + "\n")


def _replaceable_draft(draft_id: str) -> dict[str, Any]:
    """The draft to rewrite, only when rb wrote it and nobody has touched it since.

    Gmail gives a draft a new message id every time it is edited, so the id saved
    when rb wrote it proves whether the words are still rb's.
    """
    current = gws("gmail", "users", "drafts", "get", params={"userId": "me", "id": draft_id, "format": "full"})
    known = _own_drafts().get(draft_id)
    if not known or known.get("message_id") != (current.get("message") or {}).get("id"):
        raise RbError("that draft is Greg's or he has changed it; leave it alone and say in the note what you would change")
    return current


def cmd_mail_draft(args: argparse.Namespace) -> None:
    text = stdin_text()
    if not text:
        raise RbError("put the email body on stdin")
    old = _replaceable_draft(args.replace) if args.replace else None
    message = EmailMessage()
    message["From"] = GREG_ADDRESS
    message["To"] = ", ".join(args.to)
    if args.cc:
        message["Cc"] = ", ".join(args.cc)
    thread_id = None
    subject = args.subject or ""
    if args.reply_to:
        original = gws("gmail", "users", "messages", "get", params={"userId": "me", "id": args.reply_to, "format": "metadata", "metadataHeaders": ["Subject", "Message-ID", "References"]})
        headers = _headers(original)
        thread_id = original.get("threadId")
        original_subject = headers.get("subject") or ""
        subject = original_subject if original_subject.lower().startswith("re:") else f"Re: {original_subject}"
        if headers.get("message-id"):
            message["In-Reply-To"] = headers["message-id"]
            message["References"] = " ".join(part for part in (headers.get("references"), headers["message-id"]) if part)
    if old:
        old_headers = _headers(old["message"])
        if not args.reply_to and old_headers.get("in-reply-to"):
            raise RbError("the draft you are replacing is a reply; give --reply-to again so it stays in its thread")
        if thread_id and old["message"].get("threadId") != thread_id:
            raise RbError("the draft you are replacing belongs to another thread")
        subject = subject or old_headers.get("subject") or ""
    if not subject:
        raise RbError("a new email needs --subject")
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain="backyardbrains.com")
    message.set_content(f"{text}\n\n{SIGNATURE_TEXT}\n")
    paragraphs = "".join(f"<div>{line or '<br>'}</div>" for line in (escape_html(line) for line in text.splitlines()))
    message.add_alternative(f"{paragraphs}<div><br></div>{SIGNATURE_HTML}", subtype="html")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    log("mail-draft", {"to": args.to, "cc": args.cc, "subject": subject, "reply_to": args.reply_to, "replace": args.replace, "why": args.why})
    if DRY_RUN:
        return emit({"dry_run": True, "would_draft": {"to": args.to, "cc": args.cc, "subject": subject, "thread_id": thread_id, "replaces": args.replace, "body": text}})
    body = {"message": {"raw": raw, **({"threadId": thread_id} if thread_id else {})}}
    if old:
        draft = gws("gmail", "users", "drafts", "update", params={"userId": "me", "id": args.replace}, body=body)
    else:
        draft = gws("gmail", "users", "drafts", "create", params={"userId": "me"}, body=body)
    created_thread = (draft.get("message") or {}).get("threadId")
    _record_draft({"draft_id": draft.get("id"), "message_id": (draft.get("message") or {}).get("id"), "thread_id": created_thread, "to": args.to, "cc": args.cc,
                   "subject": subject, "why": args.why, **({"replaced_text": _own_words(old["message"])[:4000]} if old else {})})
    if thread_id and created_thread != thread_id:
        raise RbError(f"draft {draft.get('id')} landed outside the thread ({created_thread}); delete it and tell Greg")
    emit({"draft_id": draft.get("id"), "thread_id": created_thread, "in_thread": bool(thread_id), "note": "saved in Gmail drafts; not sent"})


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def cmd_share(args: argparse.Namespace) -> None:
    text = stdin_text()
    if not text:
        raise RbError("put the document (Markdown) on stdin")
    log("share", {"title": args.title, "page_id": args.page_id})
    if DRY_RUN:
        return emit({"dry_run": True, "would_publish": {"title": args.title, "characters": len(text)}})
    os.environ["WATSON_SHARE_ROOT"] = SHARE_ROOT
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import share_publish  # type: ignore
    result = share_publish.publish_page(args.title, text, page_id=args.page_id, actor="right-brain")
    folder = Path(SHARE_ROOT) / share_publish.OWNER_FOLDER / result["page_id"]
    owner = folder.parent.stat()
    for path in [folder, *folder.iterdir()]:  # keep the page editable by the Watson service account
        if not path.is_symlink():
            os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
    emit(result)


def _https_link(url: str) -> str:
    if not re.fullmatch(r"https://[^\s<>\"']+", url):
        raise RbError(f"a link must be an https:// address: {url[:80]!r}")
    return url


def _action_items(rows: list[dict[str, Any]], priority: str) -> list[dict[str, Any]]:
    items = []
    for row in rows:
        label = " ".join(str(row.get("label") or "").split())
        if not label:
            raise RbError("every item needs a label")
        item: dict[str, Any] = {"label": label, "detail": str(row.get("detail") or ""), "priority": priority, "kind": "act",
                                "project": str(row.get("project") or "general"), "evidence": str(row.get("evidence") or "")}
        if item["evidence"] and not re.fullmatch(r"\d{1,9}(\s*,\s*\d{1,9})*", item["evidence"]):
            raise RbError(f"evidence for {label!r} must be capture ids separated by commas")
        if row.get("task_id"):
            task_id = str(row["task_id"]).lstrip("#Tt ")
            if not task_id.isdigit() or int(task_id) < 1:
                raise RbError(f"task for {label!r} must be a task id")
            item["task_id"] = int(task_id)
        if row.get("action_url"):
            item["action_url"] = _https_link(str(row["action_url"]))
        options = row.get("options") or []
        if options or row.get("question"):
            if not row.get("question") or not 2 <= len(options) <= 4:
                raise RbError(f"a choice for {label!r} needs a question and two to four options, the one you recommend first")
            item["decision_card"] = {"question": str(row["question"]), "options": [f"{options[0]} (recommended)", *options[1:]], "input": "singleChoice"}
        items.append(item)
    return items


DASHBOARD_SECTIONS = {"BOOK": "book", "RED": "red", "WAITING": "waiting", "PREPARED": "prepared"}
DASHBOARD_FIELDS = {"task": "task_id", "project": "project", "why": "detail", "evidence": "evidence", "link": "action_url", "question": "question"}
BOOK_BLOCKED = re.compile(r"overdue|write chapters?\b|chapters? \d+\s*(?:-|–|to|through)\s*\d+", re.I)


def parse_dashboard(text: str) -> dict[str, Any]:
    """Read the plain-line dashboard format.

        CHANGED: what changed, two or three sentences
        BOOK: The next writing step that fits one session
          why: when Greg last wrote, and what is ready for him
          link: https://... (the draft itself)
        RED: Imperative action for Greg
          task: 638
          project: mit-book
          why: one line on why today
          evidence: 113664, 113518
          link: https://...
          question: What he has to choose      (only when it is a choice)
          option: The one you recommend, and why
          option: Another
        WAITING: Who owes what          (same fields)
        PREPARED: What it is            (link and why)

    Plain lines rather than JSON: the session's sandbox refuses a heredoc that
    contains braces.
    """
    plan: dict[str, Any] = {"what_changed": "", "book": [], "red": [], "waiting": [], "prepared": []}
    current: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        head, _, rest = line.partition(":")
        key = head.strip()
        value = rest.strip()
        if key.upper() == "CHANGED":
            plan["what_changed"] = value
            current = None
        elif key.upper() in DASHBOARD_SECTIONS:
            current = {"label": value}
            plan[DASHBOARD_SECTIONS[key.upper()]].append(current)
        elif current is not None and key.lower() == "option":
            current.setdefault("options", []).append(value)
        elif current is not None and key.lower() in DASHBOARD_FIELDS:
            current[DASHBOARD_FIELDS[key.lower()]] = value
        elif current is None and plan["what_changed"] and not plan["red"]:
            plan["what_changed"] += " " + line  # a CHANGED sentence that wrapped
        else:
            raise RbError(f"dashboard line not understood: {line[:80]!r}")
    for item in plan["prepared"]:
        item["title"], item["url"], item["description"] = item.pop("label"), item.pop("action_url", ""), item.pop("detail", "")
        if item["url"]:
            _https_link(item["url"])
    return plan


def cmd_dashboard(args: argparse.Namespace) -> None:
    plan = parse_dashboard(stdin_text())
    red = plan.get("red") or []
    # Greg's rule (memory 113245): every Today carries exactly one book item, the
    # next step that fits one session, with the draft linked.
    book = plan.get("book") or []
    if len(book) != 1 or not book[0].get("action_url") or not book[0].get("detail"):
        raise RbError("Today needs exactly one BOOK item, with a link to the draft and a why that says when Greg last wrote and what is ready")
    if BOOK_BLOCKED.search(f"{book[0]['label']} {book[0]['detail']}"):
        raise RbError("phrase the BOOK item as one step for one session; never whole chapters and never how late it is")
    if book[0].get("task_id"):
        raise RbError("the BOOK item takes no task id: marking one step done must not close the book")
    if len(red) > MAX_RED_ITEMS:
        raise RbError(f"at most {MAX_RED_ITEMS} Red items; put the rest under waiting")
    for row in red:
        if not str(row.get("evidence") or "").strip() and not row.get("task_id"):
            raise RbError(f"Red item {row.get('label')!r} needs evidence capture ids or a task_id")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    blocks: list[dict[str, Any]] = [{"type": "text", "placement": "summary", "title": "Today", "body": str(plan.get("what_changed") or "")[:1500]}]
    blocks.append({"type": "actions", "placement": "detail", "title": "Red: writing", "items": _action_items([{**book[0], "project": "mit-book"}], "red")})
    blocks.append({"type": "actions", "placement": "detail", "title": "Red", "items": _action_items(red, "red")})
    if plan.get("waiting"):
        blocks.append({"type": "actions", "placement": "detail", "title": "Waiting and backlog", "items": _action_items(plan["waiting"], "orange")})
    if plan.get("prepared"):
        blocks.append({"type": "document", "placement": "detail", "title": "Prepared work",
                       "items": [{"title": str(d.get("title") or ""), "url": str(d.get("url") or ""), "description": str(d.get("description") or "")} for d in plan["prepared"]]})
    snapshot = {"agent_id": "watson", "dashboard_version": f"watson:{now.isoformat().replace('+00:00', 'Z')}", "generated_at": now.isoformat().replace("+00:00", "Z"),
                "expires_at": (now + timedelta(hours=36)).isoformat().replace("+00:00", "Z"), "status": "needs_you" if red else "healthy",
                "needs_you_count": len(red), "source_ref": DASHBOARD_SOURCE_REF, "blocks": blocks}
    log("dashboard", {"book": book[0]["label"], "red": [row.get("label") for row in red], "waiting": len(plan.get("waiting") or []), "prepared": len(plan.get("prepared") or [])})
    if DRY_RUN:
        return emit({"dry_run": True, "would_publish": snapshot})
    memory("/v1/agents/status", method="POST", body=snapshot)
    readback = watson("/current-priorities")
    emit({"published": snapshot["dashboard_version"], "headline_now": (readback.get("headline") or {}).get("title"),
          "red_now": [row.get("action") for row in readback.get("recommended_now", [])], "hidden_now": readback.get("hidden_now", [])})


# --------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rb", description="Right-brain tool: read Watson, mail and calendar; write tasks, answers, notes, drafts and Today.")
    sub = parser.add_subparsers(dest="verb", required=True)

    sub.add_parser("today", help="Red items on Today now, and what is hidden and why").set_defaults(run=cmd_today)
    p = sub.add_parser("tasks", help="open tasks"); p.add_argument("--project"); p.add_argument("--owner", choices=["greg", "watson"]); p.add_argument("--due-within", type=int); p.add_argument("--all", action="store_true"); p.set_defaults(run=cmd_tasks)
    p = sub.add_parser("task", help="one task in full"); p.add_argument("id"); p.set_defaults(run=cmd_task)
    sub.add_parser("projects", help="active projects").set_defaults(run=cmd_projects)
    p = sub.add_parser("project", help="one project row"); p.add_argument("slug"); p.set_defaults(run=cmd_project)
    p = sub.add_parser("brief", help="standing rules, vocabulary and records for a question"); p.add_argument("question"); p.add_argument("--project"); p.set_defaults(run=cmd_brief)
    p = sub.add_parser("search", help="search Watson memory"); p.add_argument("query"); p.add_argument("--limit", type=int, default=8); p.add_argument("--project"); p.add_argument("--chars", type=int, default=500); p.set_defaults(run=cmd_search)
    p = sub.add_parser("capture", help="one memory capture in full"); p.add_argument("id"); p.set_defaults(run=cmd_capture)
    p = sub.add_parser("mail-search", help="Gmail search (Gmail query syntax)"); p.add_argument("query"); p.add_argument("--max", type=int, default=10); p.set_defaults(run=cmd_mail_search)
    p = sub.add_parser("mail-thread", help="every message in one Gmail thread"); p.add_argument("id"); p.add_argument("--chars", type=int, default=2500); p.set_defaults(run=cmd_mail_thread)
    p = sub.add_parser("mail-drafts", help="drafts waiting in Gmail"); p.add_argument("--max", type=int, default=15); p.set_defaults(run=cmd_mail_drafts)
    p = sub.add_parser("outbox", help="unsent drafts, mail that bounced, questions nobody answered, questions waiting on Greg, promises he made"); p.add_argument("--days", type=int, default=21); p.set_defaults(run=cmd_outbox)
    p = sub.add_parser("calendar", help="events in the next N days"); p.add_argument("--days", type=int, default=14); p.set_defaults(run=cmd_calendar)
    p = sub.add_parser("chats", help="what Greg typed in his Claude and Codex chats on this server, secrets masked"); p.add_argument("--days", type=int, default=7); p.set_defaults(run=cmd_chats)

    p = sub.add_parser("task-new", help="create a task (text on stdin)"); p.add_argument("--project", required=True); p.add_argument("--due"); p.add_argument("--owner", choices=["greg", "watson"], default="greg"); p.add_argument("--why", required=True); p.set_defaults(run=cmd_task_new)
    p = sub.add_parser("task-update", help="change a task"); p.add_argument("id"); p.add_argument("--status", choices=sorted(TASK_STATUSES)); p.add_argument("--due"); p.add_argument("--project"); p.add_argument("--snooze"); p.add_argument("--defer", action="store_true"); p.add_argument("--text", action="store_true"); p.add_argument("--why", required=True); p.set_defaults(run=cmd_task_update)
    p = sub.add_parser("answer", help="mark a Today item done, snoozed or reopened, with evidence"); p.add_argument("item"); p.add_argument("--disposition", required=True, choices=sorted(ANSWERS)); p.add_argument("--title", required=True); p.add_argument("--project", required=True); p.add_argument("--until"); p.add_argument("--why", required=True); p.set_defaults(run=cmd_answer)
    p = sub.add_parser("note", help="save a note to Watson memory (text on stdin)"); p.add_argument("--project"); p.set_defaults(run=cmd_note)
    p = sub.add_parser("project-status", help="replace a project's status text (text on stdin)"); p.add_argument("slug"); p.add_argument("--waiting-on"); p.add_argument("--why", required=True); p.set_defaults(run=cmd_project_status)
    p = sub.add_parser("mail-draft", help="save a draft in Greg's Gmail (body on stdin); never sends"); p.add_argument("--to", nargs="+", required=True); p.add_argument("--cc", nargs="*"); p.add_argument("--subject"); p.add_argument("--reply-to"); p.add_argument("--replace", metavar="DRAFT_ID", help="rewrite a draft you saved earlier, if Greg has not touched it"); p.add_argument("--why", required=True); p.set_defaults(run=cmd_mail_draft)
    p = sub.add_parser("share", help="publish a document to Greg's share site (Markdown on stdin)"); p.add_argument("--title", required=True); p.add_argument("--page-id"); p.set_defaults(run=cmd_share)
    sub.add_parser("dashboard", help="publish Today (plain lines on stdin: CHANGED / BOOK / RED / WAITING / PREPARED) and read it back").set_defaults(run=cmd_dashboard)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.run(args)
    except RbError as exc:
        log(args.verb, {"error": str(exc)})
        print(f"rb {args.verb}: {exc}", file=sys.stderr)
        return 1
    except (ValueError, KeyError) as exc:
        log(args.verb, {"error": f"{type(exc).__name__}: {exc}"})
        print(f"rb {args.verb}: bad input: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
