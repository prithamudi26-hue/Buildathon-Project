"""test_memory.py - run with:  pytest -q test_memory.py

These tests use a FAKE Geniffy, so they need no internet and no real key.
The last test talks to the REAL Geniffy and only runs if you set RUN_LIVE_GENIFFY=1
(it saves one TEST-DATA note and prints Geniffy's raw reply so you can confirm the format).
"""
import os
import tempfile

# Must be set BEFORE importing memory/db (they read the environment at import time).
os.environ["GENIFFY_API_KEY"] = os.environ.get("GENIFFY_API_KEY", "test_key_for_unit_tests")
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp.name}"

import pytest
from sqlalchemy import func, select

import db
import memory
import models
from db import Base, SessionLocal


Visit = models.Visit  # the real visits table, to prove what Forget Me does and does not erase


def _visit(pid):
    from datetime import date
    return Visit(id=f"vis-{pid}", patient_id=pid, visit_date=date.today(), reason="fever")


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    yield


class FakeGeniffy:
    def __init__(self):
        self.calls, self.n, self.down = [], 0, False

    def __call__(self, tool, args):
        if self.down:
            raise memory._GeniffyDown("ConnectError")
        self.calls.append((tool, args))
        if tool == "remember":
            self.n += 1
            return f"Saved as memory:{self.n}"
        return f"{tool} ok"


@pytest.fixture
def geniffy(monkeypatch):
    fake = FakeGeniffy()
    monkeypatch.setattr(memory, "_call", fake)
    return fake


def test_space_for_and_validation():
    assert memory.space_for("mummy01") == "user_mummy01"
    for bad in ["", "a b", "../etc", "x" * 65, None]:
        with pytest.raises(ValueError):
            memory.space_for(bad)


def test_scrub_removes_private_numbers():
    out = memory._scrub("Aadhaar 1234 5678 9012, call 9876543210, a@b.com\nAddress: 12 Park St")
    assert "1234" not in out and "9876543210" not in out and "a@b.com" not in out
    assert "Park St" not in out


def test_remember_saves_locally_and_in_patient_space(geniffy):
    r = memory.remember("mummy01", "Fever 3 days, City Care Hospital, Dr. Sen. Phone 9876543210", "visit")
    assert r["status"] == "ok"
    tool, args = geniffy.calls[0]
    assert tool == "remember" and args["project"] == "user_mummy01"
    assert "9876543210" not in args["text"]
    assert memory.recall("mummy01", "fever again")["items"][0]["kind"] == "visit"


def test_patients_never_mix(geniffy):
    memory.remember("papa01", "Sugar high", "note")
    assert memory.recall("mummy01", "sugar")["items"] == []


def test_degraded_when_geniffy_down_but_app_still_works(geniffy):
    geniffy.down = True
    r = memory.remember("mummy01", "Fever, Dr. Sen", "visit")
    assert r["status"] == "degraded"
    rec = memory.recall("mummy01", "fever again")
    assert rec["status"] == "degraded" and len(rec["items"]) == 1  # served from local index


def test_correct_replaces_old_truth(geniffy):
    old = memory.remember("papa01", "Metformin 500mg started", "medicine")["ref_id"]
    memory.remember("papa01", "Metformin changed from 500mg to 1000mg by Dr. X", "correction", replaces=old)
    assert geniffy.calls[-1][0] == "correct" and geniffy.calls[-1][1]["id"] == "memory:1"
    texts = [i["text"] for i in memory.recall("papa01", "", mode="context")["items"]]
    assert len(texts) == 1 and "1000mg" in texts[0]


def test_replace_other_patients_memory_is_refused(geniffy):
    old = memory.remember("papa01", "Metformin 500mg", "medicine")["ref_id"]
    with pytest.raises(LookupError):
        memory.remember("mummy01", "x", "correction", replaces=old)


def test_forget_me_needs_confirm_then_erases_everything(geniffy):
    memory.remember("mummy01", "Fever", "visit")
    with SessionLocal() as s:
        s.add(_visit("mummy01"))
        s.commit()
    with pytest.raises(ValueError):
        memory.forget("mummy01")
    res = memory.forget("mummy01", confirm=True, erase_records=True)
    assert res["status"] == "ok" and res["remote_deleted"] == 1
    assert geniffy.calls[-1] == ("forget", {"id": "memory:1"})
    assert memory.recall("mummy01", "", mode="context")["items"] == []
    with SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(Visit)) == 0
        audit = s.scalars(select(models.AuditLog)).all()
        assert audit[-1].action == "forget_me" and not hasattr(audit[-1], "text")


def test_forget_me_default_keeps_records_but_clears_memory(geniffy):
    memory.remember("mummy01", "Fever", "visit")
    with SessionLocal() as s:
        s.add(_visit("mummy01"))
        s.commit()
    memory.forget("mummy01", confirm=True)          # default: memory only
    assert memory.recall("mummy01", "", mode="context_i18n")["items"] == []
    with SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(Visit)) == 1


def test_context_i18n_shape(geniffy):
    memory.remember("papa01", "Visit 2026-12-10 at City Care, Dr. Sen. Reason: fever", "visit")
    it = memory.recall("papa01", "", mode="context_i18n")["items"][0]
    assert set(it) == {"id", "category", "summary_en", "summary_hi", "summary_bn", "updatedAt"}
    assert it["category"] == "Care Continuity" and isinstance(it["id"], str)
    assert it["summary_en"].startswith("Hospital visit: Visit 2026-12-10") and "recorded" not in it["summary_en"]
    assert it["summary_hi"].startswith("अस्पताल का दौरा:") and it["summary_bn"].startswith("হাসপাতাল ভিজিট:")


def test_forget_me_when_geniffy_down_keeps_no_medical_text(geniffy):
    memory.remember("mummy01", "Fever", "visit")
    geniffy.down = True
    res = memory.forget("mummy01", confirm=True)
    assert res["status"] == "degraded" and res["remote_pending"] == 1
    with SessionLocal() as s:
        row = s.scalars(select(models.MemoryRef)).one()
        assert row.text == "" and row.pending_forget
    assert memory.recall("mummy01", "", mode="context")["items"] == []


def test_forget_single_item(geniffy):
    a = memory.remember("papa01", "A", "note")["ref_id"]
    memory.remember("papa01", "B", "note")
    memory.forget("papa01", memory_id=a)
    assert len(memory.recall("papa01", "", mode="context")["items"]) == 1


def test_only_four_public_functions():
    public = [n for n, v in vars(memory).items()
              if callable(v) and not n.startswith("_") and getattr(v, "__module__", "") == "memory"]
    assert sorted(public) == ["forget", "recall", "remember", "space_for"]


@pytest.mark.skipif(os.getenv("RUN_LIVE_GENIFFY") != "1", reason="set RUN_LIVE_GENIFFY=1 to hit real Geniffy")
def test_live_geniffy_shape():
    raw = memory._call("remember", {"text": "[note] TEST DATA ONLY: Dawa Diary connection check",
                                    "project": "user_livecheck", "title": "connection check"})
    print("\nRAW remember reply:", repr(raw))
    print("Parsed id:", memory._extract_id(raw))
    print("RAW briefing reply:", repr(memory._call("briefing", {"cue": "connection check", "project": "user_livecheck"})))
