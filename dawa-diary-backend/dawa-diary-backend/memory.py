"""memory.py - the ONLY file in the project that talks to Geniffy.

Exactly 4 public functions (everything else starts with "_"):
    space_for(patient_id)                       -> "user_<id>"
    recall(patient_id, reason, mode)            -> what we remember (also the "What do you remember?" view)
    remember(patient_id, text, kind, replaces)  -> save a fact; with `replaces` it CORRECTS an old one
    forget(patient_id, memory_id, confirm)      -> forget one item, or everything ("Forget Me")

How it talks to Geniffy: Geniffy is an MCP server (https://api.geniffy.com/mcp).
MCP is just JSON-RPC over HTTP, so we use httpx and call the tools
"briefing", "remember", "correct" and "forget".

Safety rules enforced here:
  * The API key is read from .env only. It is never logged, returned or sent anywhere except Geniffy.
  * Logs contain event names and error types only - never medical text.
  * Aadhaar numbers, phone numbers, emails and "Address:" lines are removed before saving.
  * If Geniffy is down, we never crash: we answer from our local index and report "degraded".
"""
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from sqlalchemy import delete, select

from db import Base, SessionLocal
from models import AuditLog, MemoryRef

load_dotenv()
log = logging.getLogger("dawa.memory")
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx must never log request details

# --------------------------------------------------------------------------
# Startup check: refuse to start without the key, with a clear message.
# --------------------------------------------------------------------------
_KEY = os.getenv("GENIFFY_API_KEY", "").strip()
if not _KEY or _KEY.startswith("your_"):
    raise RuntimeError(
        "GENIFFY_API_KEY is missing. Copy .env.example to .env and put your real "
        "Geniffy key there. The key must stay on the server only."
    )
_URL = os.getenv("GENIFFY_MCP_URL", "https://api.geniffy.com/mcp")
_TIMEOUT = float(os.getenv("GENIFFY_TIMEOUT_SECONDS", "8"))

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_KINDS = {"visit", "medicine", "allergy", "correction", "note"}
_KEEP_TABLES = {"family_profiles", "users", "audit_log", "memory_refs"}  # not erased by Forget Me


# --------------------------------------------------------------------------
# Private: a tiny MCP client (about 60 lines, no extra dependency)
# --------------------------------------------------------------------------
class _GeniffyDown(Exception):
    """Raised for ANY Geniffy problem. Carries only a short code, never content."""


_lock = threading.Lock()  # one request at a time: simple and safe for a demo
_session_id = None
_rpc_id = 0


def _headers():
    # ASSUMPTION to verify on first run: Geniffy accepts "Authorization: Bearer <key>".
    # If your Geniffy dashboard says a different header, change ONLY this function.
    h = {
        "Authorization": f"Bearer {_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if _session_id:
        h["Mcp-Session-Id"] = _session_id
    return h


def _post(payload, want_reply=True):
    global _session_id
    try:
        r = httpx.post(_URL, json=payload, headers=_headers(), timeout=_TIMEOUT)
    except httpx.HTTPError as e:
        raise _GeniffyDown(type(e).__name__) from None
    if r.status_code == 404 and _session_id:
        _session_id = None  # session expired: caller will re-initialise
        raise _GeniffyDown("session_expired")
    if r.status_code >= 400:
        raise _GeniffyDown(f"http_{r.status_code}")
    sid = r.headers.get("mcp-session-id")
    if sid:
        _session_id = sid
    if not want_reply or not r.content:
        return None
    try:
        if "text/event-stream" in r.headers.get("content-type", ""):
            msg = None
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    cand = json.loads(line[5:].strip())
                    if "result" in cand or "error" in cand:
                        msg = cand
            if msg is None:
                raise ValueError("no message")
            return msg
        return r.json()
    except ValueError:
        raise _GeniffyDown("bad_response") from None


def _call(tool, arguments):
    """Call one Geniffy tool and return its text answer. Raises _GeniffyDown on any failure."""
    global _session_id, _rpc_id
    with _lock:
        for attempt in (1, 2):
            try:
                if not _session_id:
                    _rpc_id += 1
                    _post({"jsonrpc": "2.0", "id": _rpc_id, "method": "initialize", "params": {
                        "protocolVersion": "2025-03-26", "capabilities": {},
                        "clientInfo": {"name": "dawa-diary-backend", "version": "1.0"}}})
                    _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, want_reply=False)
                _rpc_id += 1
                msg = _post({"jsonrpc": "2.0", "id": _rpc_id, "method": "tools/call",
                             "params": {"name": tool, "arguments": arguments}})
                if "error" in msg:
                    raise _GeniffyDown("rpc_error")
                result = msg.get("result", {})
                if result.get("isError"):
                    raise _GeniffyDown("tool_error")
                return "\n".join(c.get("text", "") for c in result.get("content", [])
                                 if c.get("type") == "text")
            except _GeniffyDown as e:
                if str(e) == "session_expired" and attempt == 1:
                    continue  # one automatic retry with a fresh session
                raise
    raise _GeniffyDown("unreachable")


# --------------------------------------------------------------------------
# Private helpers
# --------------------------------------------------------------------------
_SCRUB = [
    (re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b"), "[removed]"),                 # Aadhaar-like (12 digits)
    (re.compile(r"(?:\+?91[\s-]?)?\b[6-9]\d{9}\b"), "[removed]"),            # Indian mobile number
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[removed]"),                   # email
    (re.compile(r"(?im)^\s*address\s*:.*$"), ""),                            # "Address: ..." lines
]


def _scrub(text):
    for pattern, repl in _SCRUB:
        text = pattern.sub(repl, text)
    return text.strip()


def _check_id(patient_id):
    if not isinstance(patient_id, str) or not _ID_RE.match(patient_id):
        raise ValueError("Invalid patient id")
    return patient_id


def _audit(db, actor, action, patient_id):
    db.add(AuditLog(actor=actor, action=action, patient_id=patient_id))


def _item(row):
    return {"ref_id": row.id, "kind": row.kind, "text": row.text,
            "date": row.created_at.date().isoformat(), "outdated": row.outdated}


_LABELS = {  # (English, Hindi, Bengali) label put in front of the recorded text
    "visit": ("Hospital visit", "अस्पताल का दौरा", "হাসপাতাল ভিজিট"),
    "medicine": ("Medicine", "दवाई", "ওষুধ"),
    "allergy": ("Allergy", "एलर्जी", "অ্যালার্জি"),
    "correction": ("Updated record", "अपडेट की गई जानकारी", "হালনাগাদ করা তথ্য"),
    "note": ("Note", "नोट", "নোট"),
}
_CATEGORY = {"visit": "Care Continuity", "medicine": "Ongoing Medicines",
             "correction": "Ongoing Medicines", "allergy": "Allergies", "note": "Notes"}
_NOTE_RE = re.compile(r"^\[(\w+)\]\s*(.*?)\s*(?:\(recorded [\d-]+\))?$", re.S)


def _item_i18n(row):
    """Shape used by the frontend's "What do you remember?" screen (3 languages).
    Only the label is translated; names, dates and symptoms stay exactly as recorded."""
    m = _NOTE_RE.match(row.text or "")
    body = m.group(2) if m else (row.text or "")
    en, hi, bn = _LABELS.get(row.kind, _LABELS["note"])
    return {"id": str(row.id), "category": _CATEGORY.get(row.kind, "Notes"),
            "summary_en": f"{en}: {body}", "summary_hi": f"{hi}: {body}", "summary_bn": f"{bn}: {body}",
            "updatedAt": row.created_at.date().isoformat()}


def _extract_id(answer):
    """Geniffy names things like 'memory:12'. Pull the first one out of its reply, if present."""
    m = re.search(r"\b(memory:\d+|source:[\w-]+)\b", answer or "")
    return m.group(1) if m else None


def _erase_local_rows(db, patient_id):
    """Delete this patient's history from every table (children first). Keeps profile + audit log."""
    meds = Base.metadata.tables.get("medicines")
    for t in reversed(Base.metadata.sorted_tables):
        if t.name in _KEEP_TABLES:
            continue
        if "patient_id" in t.c:
            db.execute(delete(t).where(t.c.patient_id == patient_id))
        elif "medicine_id" in t.c and meds is not None:
            db.execute(delete(t).where(t.c.medicine_id.in_(
                select(meds.c.id).where(meds.c.patient_id == patient_id))))


# --------------------------------------------------------------------------
# PUBLIC FUNCTION 1 of 4
# --------------------------------------------------------------------------
def space_for(patient_id):
    """Return this patient's private space name, e.g. "user_mummy01".

    Geniffy has no 'space' object, so we implement a space as its `project`
    label. Papa, Mummy and Dadi each get their own label and are never mixed.
    """
    return f"user_{_check_id(patient_id)}"


# --------------------------------------------------------------------------
# PUBLIC FUNCTION 2 of 4
# --------------------------------------------------------------------------
def recall(patient_id, reason_for_visit="", mode="relevant"):
    """Ask what we remember about this patient.

    mode="relevant" -> used by POST /doctor/summary. Geniffy briefing(cue=reason_for_visit).
    mode="context"  -> a readable list plus a Geniffy briefing of everything remembered.
    mode="context_i18n" -> used by GET /memory/{id}/context: the list in the frontend's 3-language
                       shape. Served from the local index (fast, no Geniffy call, never degraded).

    Returns {"status": "ok"|"degraded", "space", "briefing": str|None, "items": [...]}
    "items" always come from our local index, so the list still works when Geniffy is down.
    """
    space = space_for(patient_id)
    with SessionLocal() as db:
        rows = db.scalars(
            select(MemoryRef)
            .where(MemoryRef.patient_id == patient_id, MemoryRef.outdated.is_(False),
                   MemoryRef.pending_forget.is_(False))
            .order_by(MemoryRef.created_at.desc(), MemoryRef.id.desc()).limit(50)
        ).all()
        items = [_item(r) for r in rows]
        if mode == "context_i18n":
            return {"status": "ok", "space": space, "briefing": None,
                    "items": [_item_i18n(r) for r in rows]}
    if mode not in ("relevant", "context"):
        raise ValueError("mode must be relevant, context or context_i18n")
    if mode == "relevant":
        items = items[:10]

    status, briefing = "ok", None
    if mode == "relevant":
        cue, budget = (reason_for_visit or "general check-up")[:4000], 3000
    else:
        cue, budget = "everything remembered about this patient", 8000
    try:
        if items:  # nothing saved -> nothing to ask Geniffy
            briefing = _call("briefing", {"cue": _scrub(cue), "project": space, "budget_chars": budget})
    except _GeniffyDown as e:
        status = "degraded"
        log.warning("memory.recall degraded reason=%s", e)
    return {"status": status, "space": space, "briefing": briefing, "items": items}


# --------------------------------------------------------------------------
# PUBLIC FUNCTION 3 of 4
# --------------------------------------------------------------------------
def remember(patient_id, text, kind="note", replaces=None, key=None, actor="system"):
    """Save a fact after a visit / prescription / change.

    kind: "visit" | "medicine" | "allergy" | "correction" | "note"
    replaces: ref_id (from recall()'s items) of an OLD memory. When given, we call
              Geniffy `correct` - the old memory is marked outdated and the new truth
              is saved - instead of saving a second, conflicting note.
    Only pass what the patient said or the app recorded. Never pass phone/Aadhaar/address.
    Returns {"status": "ok"|"degraded", "ref_id": int}
    """
    space = space_for(patient_id)
    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {sorted(_KINDS)}")
    clean = _scrub(text or "")
    if not clean:
        raise ValueError("Nothing to remember")
    note = f"[{kind}] {clean} (recorded {datetime.now(timezone.utc).date().isoformat()})"

    # 1) Local first: this is the fallback copy, and gives us an id to point at.
    with SessionLocal() as db:
        old = None
        if replaces is not None:
            old = db.get(MemoryRef, replaces)
            if old is None or old.patient_id != patient_id:
                raise LookupError("Old memory not found for this patient")
            old.outdated = True
        row = MemoryRef(patient_id=patient_id, kind=kind, text=note)
        db.add(row)
        _audit(db, actor, "memory_correct" if old else "memory_save", patient_id)
        db.commit()
        db.refresh(row)
        row_id = row.id
        old_geniffy_id = old.geniffy_id if old else None

    # 2) Then Geniffy.
    status = "ok"
    try:
        if old_geniffy_id:
            answer = _call("correct", {"id": old_geniffy_id, "text": note})
        else:
            args = {"text": note, "project": space, "title": f"{kind} record"}
            if key:
                args["key"] = key
            answer = _call("remember", args)
        gid = _extract_id(answer)
        if gid and not old_geniffy_id:  # for a correction Geniffy keeps the trail itself
            with SessionLocal() as db:
                db.get(MemoryRef, row_id).geniffy_id = gid
                db.commit()
    except _GeniffyDown as e:
        status = "degraded"
        log.warning("memory.remember degraded kind=%s reason=%s", kind, e)
    return {"status": status, "ref_id": row_id}


# --------------------------------------------------------------------------
# PUBLIC FUNCTION 4 of 4
# --------------------------------------------------------------------------
def forget(patient_id, memory_id=None, confirm=False, actor="patient", erase_records=False):
    """Forget one memory (memory_id given) or EVERYTHING about the patient ("Forget Me").

    Forget Me needs confirm=True. It forgets every Geniffy item we wrote for this patient
    and clears the local memory index (this is what "erase all remembered health context" means).
    The patient's visits, medicines, allergies etc. are kept UNLESS erase_records=True.
    An audit entry with no medical text is always written.
    Returns {"status", "remote_deleted", "remote_pending", "remote_unlinked"}
    """
    space_for(patient_id)  # validates the id
    deleted = pending = unlinked = 0

    with SessionLocal() as db:
        if memory_id is not None:                         # ---- one item
            rows = [db.get(MemoryRef, memory_id)]
            if rows[0] is None or rows[0].patient_id != patient_id:
                raise LookupError("Memory not found for this patient")
        else:                                             # ---- Forget Me
            if confirm is not True:
                raise ValueError("Forget Me needs confirm=True")
            rows = db.scalars(select(MemoryRef).where(MemoryRef.patient_id == patient_id)).all()

        for row in rows:
            if not row.geniffy_id:
                unlinked += 1
                db.delete(row)
                continue
            try:
                _call("forget", {"id": row.geniffy_id})
                deleted += 1
                db.delete(row)
            except _GeniffyDown as e:
                # Could not reach Geniffy: blank the text locally and retry on the next Forget Me.
                pending += 1
                row.text, row.pending_forget, row.outdated = "", True, True
                log.warning("memory.forget pending reason=%s", e)

        if memory_id is None and erase_records:
            _erase_local_rows(db, patient_id)
        _audit(db, actor, "forget_one" if memory_id is not None else "forget_me", patient_id)
        db.commit()

    return {"status": "degraded" if pending else "ok",
            "remote_deleted": deleted, "remote_pending": pending, "remote_unlinked": unlinked}
