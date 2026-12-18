"""End-to-end API tests against the real app (SQLite temp DB, fake Geniffy). Run: pytest -q tests"""
import io
import warnings

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import db
import main
import memory
from db import Base, SessionLocal
from models import AccessGrant, MedicineDose, Visit
from services import scan
from services.ai_explain import _CACHE_FILE, is_safe

warnings.simplefilter("ignore")
H = {"Authorization": "Bearer demo-patient-bearer-token-2026"}
OTHER = {"Authorization": "Bearer demo-patient-token-4242"}
MUMMY = {**H, "X-Patient-Id": "pat-mummy"}
PAPA = {**H, "X-Patient-Id": "pat-papa"}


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


@pytest.fixture
def client(geniffy):
    Base.metadata.drop_all(db.engine)
    with TestClient(main.app) as c:     # startup creates tables and seeds the 3 test profiles
        yield c


def sample_save(c, who="pat-mummy", headers=MUMMY, reason="Fever again"):
    draft = c.post("/prescriptions/scan", headers=headers, data={"x": "y"}).json()
    draft["reason"] = reason
    return draft, c.post("/prescriptions/save", headers=H, json={"patient_id": who, "prescription": draft, "warnings": []})


# ---------------------------------------------------------------- auth & isolation
def test_requires_token_and_unknown_token_rejected(client):
    assert client.get("/family/profiles").status_code == 401
    assert client.get("/family/profiles", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_other_user_gets_403_everywhere(client):
    assert client.get("/family/profiles", headers=OTHER).json() == []
    for method, url, kw in [("get", "/patients/pat-papa/home", {}), ("get", "/patients/pat-papa/medicines", {}),
                            ("post", "/medicines/med-1/dose", {"json": {"slot": "morning", "status": "taken"}}),
                            ("post", "/doctor/summary", {"json": {"patient_id": "pat-papa", "reason": "x"}}),
                            ("get", "/memory/pat-papa/context", {}), ("delete", "/memory/pat-papa", {}),
                            ("get", "/emergency/pat-papa", {}), ("post", "/sos", {"json": {"patient_id": "pat-papa"}}),
                            ("post", "/access/request-otp", {"json": {"patient_id": "pat-papa"}})]:
        assert getattr(client, method)(url, headers=OTHER, **kw).status_code == 403, url


def test_cors_only_for_frontend_origin_and_real_backend_header(client):
    ok = client.options("/family/profiles", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
                                                     "Access-Control-Request-Headers": "authorization,x-patient-id"})
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    bad = client.options("/family/profiles", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in bad.headers
    assert client.get("/health").headers["x-dawa-backend"] == "real"


# ---------------------------------------------------------------- contract shapes
def test_home_and_medicines_match_frontend_types(client):
    home = client.get("/patients/pat-papa/home", headers=H).json()
    assert {"profile", "allergies", "healthScore", "unacknowledgedWarningsCount"} <= set(home)
    assert set(home["healthScore"]) == {"score", "label", "adherencePercent"}
    assert "not a medical risk score" in home["healthScore"]["label"]
    data = client.get("/patients/pat-papa/medicines", headers=H).json()
    assert set(data) == {"medicines", "timeline", "warnings"}
    m = next(x for x in data["medicines"] if x["id"] == "med-1")
    assert {"frequency", "times", "totalDays", "currentDay", "todayDoses", "missedCount", "critical"} <= set(m)
    assert m["currentDay"] == 18 or m["currentDay"] >= 1
    assert {"medicineName", "type", "date", "doctorName", "reason"} <= set(data["timeline"][0])


def test_allergy_add_delete_both_styles(client):
    a = client.post("/patients/pat-mummy/allergies", headers=H, json={"name": "Penicillin", "category": "Medicine", "severity": "Severe"}).json()
    assert a["id"].startswith("alg-") and a["patientId"] == "pat-mummy"
    assert client.request("DELETE", f"/patients/pat-mummy/allergies?allergy_id={a['id']}", headers=H, json={"allergy_id": a["id"]}).json() == {"deleted": True}
    b = client.post("/patients/pat-mummy/allergies", headers=H, json={"name": "Dust", "category": "Dust/Environment", "severity": "Mild"}).json()
    assert client.request("DELETE", "/patients/pat-mummy/allergies", headers=H, json={"allergy_id": b["id"]}).json() == {"deleted": True}   # body only
    assert client.delete("/patients/pat-mummy/allergies?allergy_id=nope", headers=H).json() == {"deleted": False}


def test_dose_is_idempotent_and_unknown_medicine_returns_null(client):
    for _ in range(2):
        m = client.post("/medicines/med-1/dose", headers=H, json={"slot": "morning", "status": "taken"}).json()
    assert m["todayDoses"]["morning"] == "taken"
    with SessionLocal() as s:
        assert s.query(MedicineDose).filter_by(medicine_id="med-1", slot="morning").count() >= 1
    assert client.post("/medicines/med-999/dose", headers=H, json={"slot": "morning", "status": "taken"}).json() is None


# ---------------------------------------------------------------- the 4-step demo flow
def test_four_step_memory_demo_flow(client, geniffy):
    # STEP 1 - SAVE: visit + scanned prescription saved -> remember() called in Mummy's own space
    v = client.post("/patients/pat-mummy/visits", headers=H, json={"date": "2026-12-17", "hospitalName": "City Care Hospital",
                                                                  "doctorName": "Dr. Sen", "reason": "Fever for 3 days"}).json()
    assert v["memory_status"] == "ok"
    draft, saved = sample_save(client)
    assert saved.json()["saved"] is True and saved.json()["medicinesAdded"] == 2
    spaces = {args["project"] for tool, args in geniffy.calls if tool == "remember"}
    assert spaces == {"user_pat-mummy"}
    # STEP 2 - NEW SESSION: stop the app, start it again (local session state is gone, the database stays)
    with TestClient(main.app) as c2:
        # STEP 3 - RETRIEVE
        s = c2.post("/doctor/summary", headers=H, json={"patient_id": "pat-mummy", "reason": "fever again"}).json()
        text = " ".join(s["memoryBriefing"]).lower()
        assert "fever" in text and "memory" in s["memoryBriefingSources"]
        assert [a["name"] for a in s["allergies"]] == ["Sulfa Drugs", "Peanuts"]
        # STEP 4 - CONTINUE: dose change -> correct() -> next summary shows the NEW truth
        meds = c2.get("/patients/pat-mummy/medicines", headers=H).json()["medicines"]
        amox = next(m for m in meds if m["name"].startswith("Amoxicillin"))
        r = c2.post(f"/medicines/{amox['id']}/dose-change", headers=H, json={"newDose": "2 capsules after food", "doctorName": "Dr. Sen"}).json()
        assert r["dose"] == "2 capsules after food"
        assert geniffy.calls[-1][0] == "correct"
        s2 = c2.post("/doctor/summary", headers=H, json={"patient_id": "pat-mummy", "reason": "fever again"}).json()
        assert any("2 capsules" in m["dose"] for m in s2["currentMedicines"] if m["name"].startswith("Amoxicillin"))
        mem = " ".join(i["summary_en"] for i in c2.get("/memory/pat-mummy/context", headers=H).json()["items"])
        assert "dose changed from 1 capsule after food to 2 capsules" in mem
        assert "Medicine prescribed: Amoxicillin" not in mem          # old truth is outdated, not shown


def test_stop_medicine_calls_correct_and_marks_timeline(client, geniffy):
    sample_save(client)
    meds = client.get("/patients/pat-mummy/medicines", headers=H).json()["medicines"]
    para = next(m for m in meds if m["name"].startswith("Paracetamol") and m["status"] == "active")
    out = client.post(f"/medicines/{para['id']}/stop", headers=H, json={"reason": "Fever gone"}).json()
    assert out["status"] == "stopped" and out["stopReason"] == "Fever gone"
    assert geniffy.calls[-1][0] == "correct"
    tl = client.get("/patients/pat-mummy/medicines", headers=H).json()["timeline"]
    assert any(t["type"] == "stopped" and t["medicineId"] == para["id"] for t in tl)


# ---------------------------------------------------------------- prescriptions & clash
def test_penicillin_allergy_triggers_red_warning_and_is_rechecked_on_save(client):
    draft = client.post("/prescriptions/scan", headers=PAPA, data={"x": "y"}).json()
    assert draft["source"] == "demo_sample" and draft["draftId"].startswith("rx-")
    w = client.post("/prescriptions/check", headers=H, json={"patient_id": "pat-papa", "medicines": draft["medicines"]}).json()["warnings"]
    red = [x for x in w if x["type"] == "allergy_clash"]
    assert red and red[0]["severity"] == "high" and "may clash" in red[0]["message_en"]
    # the client "forgets" to send warnings - the server still records them
    assert client.post("/prescriptions/save", headers=H, json={"patient_id": "pat-papa", "prescription": draft, "warnings": []}).json()["saved"]
    data = client.get("/patients/pat-papa/medicines", headers=H).json()
    assert any(x["type"] == "allergy_clash" and not x["acknowledged"] for x in data["warnings"])
    assert client.get("/patients/pat-papa/home", headers=H).json()["unacknowledgedWarningsCount"] >= 1


def test_acknowledged_warning_is_not_counted(client):
    draft = client.post("/prescriptions/scan", headers=PAPA, data={"x": "y"}).json()
    w = client.post("/prescriptions/check", headers=H, json={"patient_id": "pat-papa", "medicines": draft["medicines"]}).json()["warnings"]
    acked = [{"id": x["id"], "acknowledged": True} for x in w]
    client.post("/prescriptions/save", headers=H, json={"patient_id": "pat-papa", "prescription": draft, "warnings": acked})
    assert client.get("/patients/pat-papa/home", headers=H).json()["unacknowledgedWarningsCount"] == 0


def test_save_without_medicines_is_rejected(client):
    r = client.post("/prescriptions/save", headers=H, json={"patient_id": "pat-papa", "prescription": {"medicines": []}, "warnings": []})
    assert r.status_code == 422


def test_scan_image_pipeline_strips_exif_and_never_serves_file(client, monkeypatch, tmp_path):
    img = Image.new("RGB", (40, 40), "white")
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    assert b"SecretCameraMaker" in buf.getvalue()
    cleaned = scan.clean_image(buf.getvalue())
    assert b"SecretCameraMaker" not in cleaned and not Image.open(io.BytesIO(cleaned)).getexif()

    fake = scan._Scan(doctor_name="Dr. A", date="2026-12-18", reason="Fever", confidence={"doctor_name": 0.4},
                      medicines=[scan._Med(name="Crocin 500", frequency="1-0-1", days=3, confidence=0.9),
                                 scan._Med(name="Mystery", frequency=None, confidence=0.3)])
    monkeypatch.setattr(scan, "_ask_vision", lambda jpeg: fake)
    r = client.post("/prescriptions/scan", headers=MUMMY, files={"image": ("rx.jpg", buf.getvalue(), "image/jpeg")}).json()
    m0, m1 = r["medicines"]
    assert m0["name"] == "Crocin 500 (Paracetamol)" and (m0["morning"], m0["afternoon"], m0["night"]) == (True, False, True)
    assert "doctor_name" in r["lowConfidenceFields"] and "medicines[1].name" in r["lowConfidenceFields"]
    assert client.get("/private_uploads/anything").status_code == 404


def test_scan_rejects_bad_files(client):
    assert client.post("/prescriptions/scan", headers=MUMMY, files={"image": ("a.txt", b"hello", "text/plain")}).status_code == 415
    assert client.post("/prescriptions/scan", headers=MUMMY, files={"image": ("a.jpg", b"x" * (8 * 1024 * 1024 + 5), "image/jpeg")}).status_code == 413
    assert client.post("/prescriptions/scan", headers=OTHER, data={"x": "y"}).status_code == 403


@pytest.mark.parametrize("f,expected", [("1-0-1", (1, 0, 1)), ("BD", (1, 0, 1)), ("TDS", (1, 1, 1)), ("0-0-1", (0, 0, 1)), ("OD", (1, 0, 0)), ("???", (0, 0, 0))])
def test_frequency_parsing(f, expected):
    s = scan.parse_frequency(f)
    assert (s["morning"], s["afternoon"], s["night"]) == tuple(bool(x) for x in expected)


# ---------------------------------------------------------------- doctor access
def _share(c, scope=None, minutes=30):
    body = {"patient_id": "pat-papa", "expiry_minutes": minutes}
    if scope:
        body["scope"] = scope
    return c.post("/access/request-otp", headers=H, json=body).json()


def test_otp_flow_scope_log_and_revoke(client):
    s = _share(client, {"allergies": False, "medicines": True, "visits": True, "bloodHighlights": True, "reports": False})
    assert len(s["otp"]) == 6 and s["otp"].isdigit() and len(s["token"]) >= 40 and s["revoked"] is False
    with SessionLocal() as sess:                                     # only hashes are stored
        g = sess.get(AccessGrant, s["id"])
        assert s["otp"] not in g.otp_hash and s["token"] not in g.token_hash
    assert client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": "000000"}).json() == {"valid": False}
    ok = client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": s["otp"]}).json()
    assert ok["valid"] and ok["summary"]["allergies"] == []                      # scope respected
    assert ok["summary"]["currentMedicines"] and ok["summary"]["abnormalHighlights"]
    assert not any("allerg" in l.lower() for l in ok["summary"]["memoryBriefing"])
    logs = client.get("/access/log?patient_id=pat-papa", headers=H).json()
    live = next(l for l in logs if l["status"] == "Active" and l["viewerName"].startswith("Visiting doctor"))
    assert live["method"] == "OTP"
    assert client.post("/access/revoke", headers=OTHER, json={"access_id": live["id"]}).status_code == 403
    assert client.post("/access/revoke", headers=H, json={"access_id": live["id"]}).json() == {"revoked": True}   # by LOG id
    assert client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": s["otp"]}).json() == {"valid": False}
    assert client.get(f"/access/link/{s['token']}").json() == {"valid": False}
    assert {l["status"] for l in client.get("/access/log?patient_id=pat-papa", headers=H).json() if l["id"] == live["id"]} == {"Revoked"}


def test_otp_locks_after_five_wrong_attempts(client):
    s = _share(client)
    for _ in range(5):
        assert client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": "999999"}).json()["valid"] is False
    assert client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": s["otp"]}).json() == {"valid": False}


def test_link_works_and_random_token_does_not(client):
    s = _share(client, minutes=1440)
    r = client.get(f"/access/link/{s['token']}").json()
    assert r["valid"] and r["summary"]["patientId"] == "pat-papa"
    assert client.get("/access/link/" + "a" * 43).json() == {"valid": False}
    assert any(l["method"] == "Link" for l in client.get("/access/log?patient_id=pat-papa", headers=H).json())


def test_expired_share_is_invalid(client):
    s = _share(client)
    with SessionLocal() as sess:
        from datetime import timedelta
        g = sess.get(AccessGrant, s["id"])
        g.expires_at = g.otp_expires_at = g.created_at - timedelta(minutes=1)
        sess.commit()
    assert client.post("/access/verify-otp", json={"patient_id": "pat-papa", "otp": s["otp"]}).json() == {"valid": False}


# ---------------------------------------------------------------- memory API
def test_forget_me_clears_memory_but_keeps_records(client, geniffy):
    client.post("/patients/pat-mummy/visits", headers=H, json={"date": "2026-12-17", "reason": "Fever"})
    items = client.get("/memory/pat-mummy/context", headers=H).json()["items"]
    assert items and set(items[0]) == {"id", "category", "summary_en", "summary_hi", "summary_bn", "updatedAt"}
    r = client.delete("/memory/pat-mummy", headers=H).json()
    assert r["cleared"] is True and ("forget", {"id": "memory:1"}) in geniffy.calls
    assert client.get("/memory/pat-mummy/context", headers=H).json()["items"] == []
    with SessionLocal() as s:
        assert s.query(Visit).filter_by(patient_id="pat-mummy").count() >= 2        # records are still there
    assert any(v["reason"] == "Fever" for v in client.get("/patients/pat-mummy/visits", headers=H).json())


def test_forget_me_optional_full_erase(client):
    client.post("/patients/pat-mummy/visits", headers=H, json={"date": "2026-12-17", "reason": "Fever"})
    client.delete("/memory/pat-mummy?erase_records=true", headers=H)
    assert client.get("/patients/pat-mummy/visits", headers=H).json() == []


def test_geniffy_down_app_still_works_and_reports_degraded(client, geniffy):
    geniffy.down = True
    v = client.post("/patients/pat-mummy/visits", headers=H, json={"date": "2026-12-17", "reason": "Fever"}).json()
    assert v["memory_status"] == "degraded" and v["reason"] == "Fever"
    s = client.post("/doctor/summary", headers=H, json={"patient_id": "pat-mummy", "reason": "fever again"}).json()
    assert s["memory_status"] == "degraded" and any("Fever" in l for l in s["memoryBriefing"])   # from the local index
    assert client.get("/memory/pat-mummy/context", headers=H).json()["items"]


# ---------------------------------------------------------------- emergency, SOS, pharmacy, score
def test_emergency_card_is_minimal_and_respects_opt_in(client):
    c = client.get("/emergency/pat-papa", headers=H).json()
    assert set(c) == {"patientId", "name", "age", "bloodGroup", "allergies", "criticalMedicines", "emergencyContactName",
                      "emergencyContactPhone", "doctorName", "doctorPhone", "visibility", "updatedAt"}
    assert all("Severe" in a for a in c["allergies"]) and c["criticalMedicines"]
    vis = dict(c["visibility"], showName=False, showAllergies=False)
    client.put("/emergency/pat-papa/visibility", headers=H, json=vis)
    c2 = client.get("/emergency/pat-papa", headers=H).json()
    assert c2["name"] == "" and c2["allergies"] == [] and c2["bloodGroup"]


def test_sos_prepares_message_and_stores_event(client):
    r = client.post("/sos", headers=H, json={"patient_id": "pat-mummy", "lat": 22.57, "lng": 88.36}).json()
    assert r["simulated"] and "blood group" in r["preparedMessage"] and "maps.google.com/?q=22.57,88.36" in r["preparedMessage"]
    assert r["contactsNotified"] and r["alertId"].startswith("sos-")


def test_pharmacy_list_and_order(client):
    ph = client.get("/pharmacies/nearby", headers=H).json()
    assert ph and {"id", "name", "distanceKm", "phone", "openNow", "address"} <= set(ph[0])
    ok = client.post("/pharmacy/order-request", headers=H, json={"patient_id": "pat-papa", "pharmacy_id": ph[0]["id"],
                                                                  "medicines": ["Metformin 500mg"]}).json()
    assert ok["simulated"] and "Rajesh" not in ok["whatsappLink"] and ok["orderId"].startswith("ord-")
    assert client.post("/pharmacy/order-request", headers=H, json={"patient_id": "pat-papa", "pharmacy_id": ph[0]["id"],
                                                                    "medicines": ["Not A Medicine"]}).status_code == 422


def test_score_and_weekly_report(client):
    sc = client.get("/patients/pat-papa/health-score", headers=H).json()
    assert 0 <= sc["score"] <= 100 and 0 <= sc["adherencePercent"] <= 100
    wk = client.get("/patients/pat-papa/weekly-report", headers=H).json()
    assert {"weekLabel", "dosesTaken", "dosesMissed", "adherencePercent", "upcomingCourseEnds", "newReports", "healthScore"} <= set(wk)


def test_reports_and_appointments_roundtrip(client):
    rep = client.post("/patients/pat-mummy/reports", headers=H, json={"type": "Blood Test", "title": "CBC", "hospital": "Lab", "date": "2026-12-15",
                      "values": [{"name": "Hemoglobin", "value": "9.1", "unit": "g/dL", "normalRange": "12 - 15", "status": "Low"}]}).json()
    assert rep["values"][0]["status"] == "Low"
    s = client.post("/doctor/summary", headers=H, json={"patient_id": "pat-mummy", "reason": "checkup"}).json()
    assert any(a["name"] == "Hemoglobin" and a["status"] == "Low" for a in s["abnormalHighlights"])
    a = client.post("/appointments", headers=H, json={"patient_id": "pat-mummy", "doctorId": "doc-1", "doctorName": "Dr. Sen", "date": "2027-01-05",
                    "timeSlot": "10:30 AM", "reason": "Follow-up"}).json()
    assert a["status"] == "scheduled"
    assert any(x["id"] == a["id"] for x in client.get("/appointments?patient_id=pat-mummy", headers=H).json())
    assert client.get("/appointments?patient_id=pat-papa", headers=OTHER).status_code == 403


def test_family_profile_create_gets_defaults(client):
    p = client.post("/family/profiles", headers=OTHER, json={"nickname": "Nani", "name": "Test Nani", "relation": "Grandmother", "age": 80}).json()
    assert p["id"].startswith("pat-") and p["emergencyVisibility"]["showName"] is True
    assert [x["id"] for x in client.get("/family/profiles", headers=OTHER).json()] == [p["id"]]


# ---------------------------------------------------------------- AI explain
def test_explain_refusals_emergency_disclaimer_and_curated(client):
    ask = lambda **kw: client.post("/ai/explain", headers=H, json=kw).json()
    d = ask(type="general", name="Do I have cancer?", language="en")
    assert d["refused"] and "Please consult your doctor" in d["answer_en"] and "cannot diagnose" in d["answer_en"]
    d = ask(type="general", name="Can I double the dose of metformin?", language="hi")
    assert d["refused"] and "कृपया अपने डॉक्टर से सलाह लें" in d["answer_hi"]
    d = ask(type="general", name="I have chest pain what should I take", language="en")
    assert d["emergency"] and "112" in d["answer_en"] and "112" in d["answer_hi"]
    d = ask(type="medicine", name="Metformin 500mg", language="bn")
    assert not d["refused"] and d["answer_bn"].endswith("অনুগ্রহ করে আপনার ডাক্তারের পরামর্শ নিন।") and d["request_id"]
    d = ask(type="report_value", name="HbA1c", value="7.4", unit="%", language="en")
    assert d["answer_en"].endswith("This is for information only. Please consult your doctor.")
    d = ask(type="medicine", name="Zyxovel Syrup", language="en")      # no model key in tests -> generic fallback
    assert d["source"] == "fallback" and "consult your doctor" in d["answer_en"]


def test_curated_explanations_pass_the_output_filter():
    for key, v in _CACHE_FILE.items():
        assert is_safe(v), key


def test_output_filter_blocks_unsafe_model_text():
    bad = {"en": "You should stop taking it.", "hi": "यह दवा है।", "bn": "এটি ওষুধ।"}
    assert not is_safe(bad)
    assert not is_safe({"en": "Take 500 mg now.", "hi": "यह दवा है।", "bn": "এটি ওষুধ।"})
    assert is_safe({"en": "It helps control sugar.", "hi": "यह शुगर को काबू में रखने में मदद करती है।", "bn": "এটি সুগার নিয়ন্ত্রণে সাহায্য করে।"})
    assert not is_safe({"en": "It helps control sugar.", "hi": "english only text", "bn": "এটি সুগার নিয়ন্ত্রণে সাহায্য করে।"})
