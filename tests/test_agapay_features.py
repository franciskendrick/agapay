"""Tests for Agapay features: contact masking, PayMongo escrow, 48h disputes,
study repository quotas, peer study rooms, verification badges, and org events.
"""

import pytest

from services.agapay_service import (
    check_in_org_event,
    confirm_session_completion,
    create_org_event,
    create_peer_room,
    get_shareable_portfolio,
    get_thread,
    join_peer_room,
    open_dispute,
    pay_for_session,
    publish_resource,
    resolve_dispute,
    review_verification_request,
    rsvp_org_event,
    send_message,
    submit_verification_request,
    switch_plan,
    view_resource,
)
from services.auth_service import AuthError, register
from services.migrations import ensure_database
from src.database import Database


@pytest.fixture
def agapay_db(tmp_path):
    db_file = tmp_path / "test_agapay.db"
    ensure_database(db_file)
    db = Database(db_file)
    yield db
    db.close()


def _make_member(db, email, role="both", name="Test User"):
    return register(db, name, email, "Password123!", "Password123!", role, 2, "BSCS")


def test_contact_masking_and_integrity_flagging(agapay_db):
    u1 = _make_member(agapay_db, "stud@agapay.test", "student", "Student One")
    u2 = _make_member(agapay_db, "tut@agapay.test", "tutor", "Tutor One")

    res = send_message(agapay_db, u1["user_id"], u2["user_id"], "Call me at 09171234567 or https://discord.gg/abc")
    assert res["masked"] is True
    assert res["flagged"] is False

    res2 = send_message(agapay_db, u1["user_id"], u2["user_id"], "Can you help with my live quiz?")
    assert res2["flagged"] is True

    thread, paid = get_thread(agapay_db, u1["user_id"], u2["user_id"])
    assert paid is False
    assert "[hidden until first paid booking]" in thread[0]["masked_body"]


def test_payment_escrow_confirm_and_dispute(agapay_db):
    u1 = _make_member(agapay_db, "s1@agapay.test", "student", "Student Pay")
    u2 = _make_member(agapay_db, "t1@agapay.test", "tutor", "Tutor Pay")
    agapay_db.execute("UPDATE tutors SET verified = 1, hourly_rate = 250 WHERE tutor_id = ?", (u2["tutor_id"],))
    sub = agapay_db.fetch_one("SELECT subject_id FROM subjects LIMIT 1")
    cur = agapay_db.execute(
        """INSERT INTO sessions (student_id, tutor_id, subject_id, session_date, start_time, end_time, status)
           VALUES (?, ?, ?, '2026-12-20', '10:00', '11:00', 'confirmed')""",
        (u1["student_id"], u2["tutor_id"], sub["subject_id"]),
    )
    sid = cur.lastrowid

    # Free user pays PHP 20 fee
    pay_res = pay_for_session(agapay_db, u1["user_id"], sid, "GCash")
    assert pay_res["fee"] == 20
    assert pay_res["total"] == 270

    # Confirm releases payout
    rel = confirm_session_completion(agapay_db, u1["user_id"], sid)
    assert rel["released"] == 250.0


def test_dispute_and_admin_resolution(agapay_db):
    u1 = _make_member(agapay_db, "s2@agapay.test", "student", "Student Disp")
    u2 = _make_member(agapay_db, "t2@agapay.test", "tutor", "Tutor Disp")
    admin = agapay_db.fetch_one("SELECT user_id FROM users WHERE role = 'admin'")
    if not admin:
        agapay_db.execute(
            "INSERT INTO users (email, password_hash, role, display_name) VALUES ('admin@agapay.test', 'x', 'admin', 'COO')"
        )
        admin = agapay_db.fetch_one("SELECT user_id FROM users WHERE role = 'admin'")

    agapay_db.execute("UPDATE tutors SET verified = 1 WHERE tutor_id = ?", (u2["tutor_id"],))
    sub = agapay_db.fetch_one("SELECT subject_id FROM subjects LIMIT 1")
    sid = agapay_db.execute(
        """INSERT INTO sessions (student_id, tutor_id, subject_id, session_date, start_time, end_time, status)
           VALUES (?, ?, ?, '2026-12-21', '14:00', '15:00', 'confirmed')""",
        (u1["student_id"], u2["tutor_id"], sub["subject_id"]),
    ).lastrowid

    pay_for_session(agapay_db, u1["user_id"], sid, "Maya")
    open_dispute(agapay_db, u1["user_id"], sid, "Tutor No-Show", "Waited 20 mins")
    d = agapay_db.fetch_one("SELECT dispute_id FROM disputes WHERE session_id = ?", (sid,))
    resolve_dispute(agapay_db, admin["user_id"], d["dispute_id"], "resolved_refund", "Confirmed no-show")
    sess = agapay_db.fetch_one("SELECT payment_status FROM sessions WHERE session_id = ?", (sid,))
    assert sess["payment_status"] == "refunded"


def test_repository_and_peer_room_quotas_and_plans(agapay_db):
    u = _make_member(agapay_db, "plan@agapay.test", "both", "Plan User")
    # Cannot publish on Free
    with pytest.raises(AuthError):
        publish_resource(agapay_db, u["user_id"], "S-ITCS112", "DLSU-D", "My Notes", "Notes", "Body", True)

    switch_plan(agapay_db, u["user_id"], "tutor_pro")
    publish_resource(agapay_db, u["user_id"], "S-ITCS112", "DLSU-D", "My Notes", "Notes", "Body", True)

    rid = create_peer_room(agapay_db, u["user_id"], "S-ITCS112", "DLSU-D", "Finals Cram")
    room = join_peer_room(agapay_db, u["user_id"], rid)
    assert room["course_code"] == "S-ITCS112"


def test_verification_badges_portfolio_and_orgs(agapay_db):
    u = _make_member(agapay_db, "ver@agapay.test", "tutor", "Verify Tutor")
    agapay_db.execute(
        "INSERT INTO users (email, password_hash, role, display_name) VALUES ('coo@agapay.test', 'x', 'admin', 'COO')"
    )
    admin = agapay_db.fetch_one("SELECT user_id FROM users WHERE email = 'coo@agapay.test'")

    submit_verification_request(agapay_db, u["user_id"], "ver@dlsud.edu.ph", "School ID", "COR-123", "S-ITCS112", "3.75", True)
    req = agapay_db.fetch_one("SELECT request_id FROM verification_requests WHERE tutor_id = ?", (u["tutor_id"],))
    review_verification_request(
        agapay_db, admin["user_id"], req["request_id"], True,
        {"verified_student": True, "course_verified": True, "top_performer": True, "trusted_tutor": False},
        "Approved",
    )
    port = get_shareable_portfolio(agapay_db, u["tutor_id"])
    assert port["tutor"]["badge_top_performer"] == 1

    # Org event RSVP & check-in
    stud = _make_member(agapay_db, "orgstud@agapay.test", "student", "Org Student")
    create_org_event(agapay_db, stud["user_id"], "CICS SG", "S-ITCS112", "Review", "2026-12-15", "18:00", "20:00")
    ev = agapay_db.fetch_one("SELECT event_id FROM org_events ORDER BY event_id DESC LIMIT 1")
    rsvp_org_event(agapay_db, stud["user_id"], ev["event_id"])
    check_in_org_event(agapay_db, stud["user_id"], ev["event_id"])
    reg = agapay_db.fetch_one("SELECT attended FROM org_registrations WHERE event_id = ? AND user_id = ?", (ev["event_id"], stud["user_id"]))
    assert reg["attended"] == 1
