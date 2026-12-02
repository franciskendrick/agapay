"""Agapay platform services: messaging with contact masking, PayMongo-style
payments & 48h protection window, disputes, multi-tiered verification,
BIR tax onboarding, study repository, peer study rooms, subscriptions,
and AGAPAY for Orgs.
"""

import re
from datetime import datetime

from services.auth_service import AuthError, PermissionDenied, require_role

UNIVERSITIES = [
    "DLSU-D",
    "DLSMHSI",
    "PCU-Dasmariñas",
    "NU-Dasmariñas",
    "EAC-Cavite",
    "ICC-Dasmariñas",
    "KLD",
    "UST",
    "Mapúa",
    "DLSU-Manila",
    "UP Manila",
    "UP Diliman",
    "ADMU",
]

PURPOSES = [
    "Concept Review",
    "Practice Problems",
    "Review of Submitted Work",
    "Exam Preparation",
]

DISPUTE_REASONS = [
    "Tutor No-Show",
    "Lateness (>15 mins)",
    "Poor Session Quality",
    "Academic Integrity Concern",
    "Misconduct / Harassment",
]

PLANS = {
    "free": {
        "name": "Free",
        "price_label": "PHP 0",
        "who": "Students & Tutors",
        "tagline": "Core matching, schedule-conflict labels, free session room & chat.",
    },
    "study_pass_monthly": {
        "name": "Study Pass (Monthly)",
        "price_label": "PHP 79 / month",
        "who": "Students",
        "tagline": "PHP 20 session fee waived, unlimited repository & peer rooms, 7-day recordings, exam-week priority.",
    },
    "study_pass_semester": {
        "name": "Study Pass (Semester)",
        "price_label": "PHP 299 / semester",
        "who": "Students",
        "tagline": "All Study Pass perks for 5 months (~PHP 60/mo).",
    },
    "tutor_pro": {
        "name": "Tutor Pro",
        "price_label": "PHP 149 / month",
        "who": "Tutors",
        "tagline": "Unlimited course codes, featured placement, analytics, publish to repository & shareable portfolio.",
    },
    "org": {
        "name": "AGAPAY for Orgs",
        "price_label": "PHP 499 / month",
        "who": "Student Organizations",
        "tagline": "Up to 4 group review sessions/month for up to 40 participants with attendance tracking.",
    },
}

_INTEGRITY_PATTERNS = [
    re.compile(r"\b(live\s+quiz|live\s+exam|take[- ]home\s+exam|answer\s+key)\b", re.I),
    re.compile(r"\b(do\s+my\s+homework|answer\s+my\s+exam|graded\s+lab|cheat)\b", re.I),
]

_CONTACT_PATTERNS = [
    re.compile(r"(?:\+?63|0)9\d{2}[\s-]?\d{3}[\s-]?\d{4}"),
    re.compile(r"https?://\S+", re.I),
    re.compile(r"\b(?:discord\.gg|meet\.google\.com|fb\.com|m\.me|t\.me)/\S+", re.I),
]


def check_integrity_keywords(text):
    if not text:
        return False
    return any(p.search(text) for p in _INTEGRITY_PATTERNS)


def has_study_pass(plan):
    return plan in ("study_pass_monthly", "study_pass_semester", "org")


def has_tutor_pro(plan):
    return plan in ("tutor_pro", "org")


def _has_paid_booking_between(db, user_a, user_b):
    ua = db.fetch_one("SELECT student_id, tutor_id FROM users WHERE user_id = ?", (user_a,))
    ub = db.fetch_one("SELECT student_id, tutor_id FROM users WHERE user_id = ?", (user_b,))
    if not ua or not ub:
        return False
    pairs = []
    if ua["student_id"] and ub["tutor_id"]:
        pairs.append((ua["student_id"], ub["tutor_id"]))
    if ub["student_id"] and ua["tutor_id"]:
        pairs.append((ub["student_id"], ua["tutor_id"]))
    for sid, tid in pairs:
        row = db.fetch_one(
            "SELECT 1 FROM sessions WHERE student_id = ? AND tutor_id = ? "
            "AND payment_status IN ('held', 'released')",
            (sid, tid),
        )
        if row:
            return True
    return False


def mask_contacts_if_unpaid(db, sender_user_id, receiver_user_id, body):
    if _has_paid_booking_between(db, sender_user_id, receiver_user_id):
        return body, False
    masked = body
    changed = False
    for pat in _CONTACT_PATTERNS:
        if pat.search(masked):
            masked = pat.sub("[hidden until first paid booking]", masked)
            changed = True
    return masked, changed


# ---------------------------------------------------------------------------
# Messaging
# ---------------------------------------------------------------------------
def send_message(db, sender_user_id, receiver_user_id, body, session_id=None):
    require_role(db, sender_user_id, "member")
    text = (body or "").strip()
    if not text:
        raise AuthError("Message cannot be empty.")
    if sender_user_id == receiver_user_id:
        raise AuthError("You cannot message yourself.")
    masked_body, has_masked = mask_contacts_if_unpaid(db, sender_user_id, receiver_user_id, text)
    flagged = 1 if check_integrity_keywords(text) else 0
    db.execute(
        """INSERT INTO messages
           (sender_user_id, receiver_user_id, session_id, body, masked_body,
            has_masked_contact, flagged_integrity)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (sender_user_id, receiver_user_id, session_id, text[:1000], masked_body[:1000],
         1 if has_masked else 0, flagged),
    )
    return {"masked": has_masked, "flagged": bool(flagged)}


def list_conversations(db, user_id):
    rows = db.fetch_all(
        """SELECT u.user_id,
                  COALESCE(s.name, t.name, u.display_name, u.email) AS name,
                  COALESCE(s.university, t.university, 'DLSU-D') AS university,
                  u.tutor_id, u.student_id,
                  MAX(m.created_at) AS last_at,
                  SUM(CASE WHEN m.receiver_user_id = ? AND m.is_read = 0 THEN 1 ELSE 0 END) AS unread
           FROM users u
           LEFT JOIN students s ON s.student_id = u.student_id
           LEFT JOIN tutors t ON t.tutor_id = u.tutor_id
           JOIN messages m ON (m.sender_user_id = u.user_id AND m.receiver_user_id = ?)
                           OR (m.receiver_user_id = u.user_id AND m.sender_user_id = ?)
           WHERE u.user_id != ?
           GROUP BY u.user_id
           ORDER BY last_at DESC""",
        (user_id, user_id, user_id, user_id),
    )
    return rows


def list_messageable_users(db, user_id):
    return db.fetch_all(
        """SELECT u.user_id,
                  COALESCE(s.name, t.name, u.display_name, u.email) AS name,
                  COALESCE(s.university, t.university, 'DLSU-D') AS university,
                  u.student_id, u.tutor_id
           FROM users u
           LEFT JOIN students s ON s.student_id = u.student_id
           LEFT JOIN tutors t ON t.tutor_id = u.tutor_id
           WHERE u.role = 'member' AND u.is_active = 1 AND u.user_id != ?
           ORDER BY name""",
        (user_id,),
    )


def get_thread(db, user_id, other_user_id):
    db.execute(
        "UPDATE messages SET is_read = 1 WHERE sender_user_id = ? AND receiver_user_id = ? AND is_read = 0",
        (other_user_id, user_id),
    )
    paid = _has_paid_booking_between(db, user_id, other_user_id)
    msgs = db.fetch_all(
        """SELECT m.*,
                  COALESCE(s.name, t.name, u.display_name, u.email) AS sender_name
           FROM messages m
           JOIN users u ON u.user_id = m.sender_user_id
           LEFT JOIN students s ON s.student_id = u.student_id
           LEFT JOIN tutors t ON t.tutor_id = u.tutor_id
           WHERE (m.sender_user_id = ? AND m.receiver_user_id = ?)
              OR (m.sender_user_id = ? AND m.receiver_user_id = ?)
           ORDER BY m.created_at ASC, m.message_id ASC""",
        (user_id, other_user_id, other_user_id, user_id),
    )
    return msgs, paid


# ---------------------------------------------------------------------------
# Payments, Protection Window & Disputes
# ---------------------------------------------------------------------------
def pay_for_session(db, user_id, session_id, method):
    user = require_role(db, user_id, "student")
    row = db.fetch_one(
        """SELECT s.*, t.hourly_rate AS tutor_rate
           FROM sessions s
           JOIN tutors t ON t.tutor_id = s.tutor_id
           WHERE s.session_id = ?""",
        (session_id,),
    )
    if not row or row["student_id"] != user["student_id"]:
        raise PermissionDenied("You do not have access to this session.")
    if row["status"] != "confirmed":
        raise AuthError("Tutor must accept the booking before payment.")
    if row["payment_status"] in ("held", "released"):
        raise AuthError("This session is already paid.")
    if method not in ("GCash", "Maya", "QR Ph", "Card"):
        raise AuthError("Select a valid PayMongo payment method.")

    plan = user.get("plan", "free")
    fee = 0 if has_study_pass(plan) else 20
    rate = row["tutor_rate"] or 200
    rec = 1 if (has_study_pass(plan)) else 0
    db.execute(
        """UPDATE sessions
           SET hourly_rate = ?, platform_fee = ?, payment_status = 'held',
               payment_method = ?, has_recording = ?
           WHERE session_id = ?""",
        (rate, fee, method, rec, session_id),
    )
    return {"rate": rate, "fee": fee, "total": rate + fee}


def confirm_session_completion(db, user_id, session_id):
    user = require_role(db, user_id, "student")
    row = db.fetch_one("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
    if not row or row["student_id"] != user["student_id"]:
        raise PermissionDenied("You do not have access to this session.")
    if row["payment_status"] != "held":
        raise AuthError("Only held payments can be confirmed.")

    rate = float(row["hourly_rate"] or 200)
    tutor = db.fetch_one("SELECT * FROM tutors WHERE tutor_id = ?", (row["tutor_id"],))
    prev_cum = float(tutor["bir_cumulative_remittance"] or 0)
    new_cum = prev_cum + rate
    needs_withholding = (tutor["bir_status"] != "sworn_below_500k") or (new_cum > 500000)
    wht = round(rate * 0.5 * 0.01, 2) if needs_withholding else 0.0
    net = round(rate - wht, 2)

    db.execute("UPDATE sessions SET payment_status = 'released' WHERE session_id = ?", (session_id,))
    db.execute(
        "UPDATE tutors SET bir_cumulative_remittance = ? WHERE tutor_id = ?",
        (new_cum, row["tutor_id"]),
    )
    period = datetime.now().strftime("%b %Y (Bi-weekly)")
    db.execute(
        """INSERT INTO tutor_payouts (tutor_id, amount, withholding_tax, net_amount, period_label, status)
           VALUES (?, ?, ?, ?, ?, 'scheduled')""",
        (row["tutor_id"], rate, wht, net, period),
    )
    return {"released": rate, "withholding": wht, "net": net}


def open_dispute(db, user_id, session_id, reason, details=""):
    user = require_role(db, user_id, "student")
    row = db.fetch_one("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
    if not row or row["student_id"] != user["student_id"]:
        raise PermissionDenied("You do not have access to this session.")
    if row["payment_status"] != "held":
        raise AuthError("Disputes can be opened during the 48-hour protection window while payment is held.")
    if not reason:
        raise AuthError("Choose a dispute reason.")
    db.execute("UPDATE sessions SET payment_status = 'disputed' WHERE session_id = ?", (session_id,))
    db.execute(
        "INSERT INTO disputes (session_id, reporter_user_id, reason, details) VALUES (?, ?, ?, ?)",
        (session_id, user_id, reason, (details or "").strip()[:500]),
    )


def resolve_dispute(db, admin_user_id, dispute_id, outcome, note=""):
    require_role(db, admin_user_id, "admin")
    d = db.fetch_one("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,))
    if not d:
        raise AuthError("Dispute not found.")
    if outcome not in ("resolved_refund", "resolved_partial", "resolved_tutor"):
        raise AuthError("Invalid outcome.")
    pay_status = "refunded" if outcome in ("resolved_refund", "resolved_partial") else "released"
    db.execute(
        "UPDATE disputes SET status = ?, resolution_note = ?, resolved_at = CURRENT_TIMESTAMP WHERE dispute_id = ?",
        (outcome, (note or "").strip()[:300], dispute_id),
    )
    db.execute("UPDATE sessions SET payment_status = ? WHERE session_id = ?", (pay_status, d["session_id"]))


# ---------------------------------------------------------------------------
# BIR Tax Onboarding & Tutor Scheduling Controls
# ---------------------------------------------------------------------------
def update_bir_onboarding(db, user_id, bir_status, cor_submitted, sworn_submitted):
    user = require_role(db, user_id, "tutor")
    if bir_status not in ("unregistered", "sworn_below_500k", "registered_above_500k"):
        raise AuthError("Invalid BIR status.")
    db.execute(
        """UPDATE tutors
           SET bir_status = ?, bir_cor_submitted = ?, bir_sworn_submitted = ?
           WHERE tutor_id = ?""",
        (bir_status, 1 if cor_submitted else 0, 1 if sworn_submitted else 0, user["tutor_id"]),
    )


def update_tutor_agapay_settings(db, user_id, hourly_rate, relief_pool, exam_pledge):
    user = require_role(db, user_id, "tutor")
    if not (50 <= hourly_rate <= 2000):
        raise AuthError("Hourly rate must be between PHP 50 and PHP 2,000.")
    db.execute(
        """UPDATE tutors
           SET hourly_rate = ?, relief_pool = ?, exam_pledge = ?,
               badge_exam_ready = CASE WHEN ? = 1 THEN 1 ELSE badge_exam_ready END
           WHERE tutor_id = ?""",
        (hourly_rate, 1 if relief_pool else 0, 1 if exam_pledge else 0,
         1 if exam_pledge else 0, user["tutor_id"]),
    )


def get_tutor_finance_summary(db, tutor_id):
    tutor = db.fetch_one("SELECT * FROM tutors WHERE tutor_id = ?", (tutor_id,))
    payouts = db.fetch_all(
        "SELECT * FROM tutor_payouts WHERE tutor_id = ? ORDER BY payout_id DESC", (tutor_id,)
    )
    held = db.fetch_one(
        "SELECT COALESCE(SUM(hourly_rate), 0) AS total FROM sessions WHERE tutor_id = ? AND payment_status = 'held'",
        (tutor_id,),
    )["total"]
    released = db.fetch_one(
        "SELECT COALESCE(SUM(net_amount), 0) AS total FROM tutor_payouts WHERE tutor_id = ?",
        (tutor_id,),
    )["total"]
    return {
        "tutor": tutor,
        "payouts": payouts,
        "held_balance": held,
        "released_total": released,
        "cum_remittance": float(tutor["bir_cumulative_remittance"] or 0),
        "near_400k_alert": float(tutor["bir_cumulative_remittance"] or 0) >= 400000,
    }


# ---------------------------------------------------------------------------
# Multi-Tiered Verification & Shareable Portfolio
# ---------------------------------------------------------------------------
def submit_verification_request(db, user_id, school_email, id_type, cor_ref, course_code, grade_value, honors_claim=False):
    user = require_role(db, user_id, "tutor")
    if not (school_email and cor_ref and course_code and grade_value):
        raise AuthError("Complete all verification fields.")
    db.execute(
        """INSERT INTO verification_requests
           (tutor_id, school_email, id_type, cor_ref, course_code, grade_value, honors_claim)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user["tutor_id"], school_email.strip(), id_type, cor_ref.strip(),
         course_code.strip().upper(), grade_value.strip(), 1 if honors_claim else 0),
    )


def review_verification_request(db, admin_user_id, request_id, approve, badge_flags, note=""):
    require_role(db, admin_user_id, "admin")
    req = db.fetch_one("SELECT * FROM verification_requests WHERE request_id = ?", (request_id,))
    if not req:
        raise AuthError("Verification request not found.")
    status = "approved" if approve else "rejected"
    db.execute(
        """UPDATE verification_requests
           SET status = ?, reviewer_note = ?, reviewed_at = CURRENT_TIMESTAMP
           WHERE request_id = ?""",
        (status, (note or "").strip()[:300], request_id),
    )
    if approve:
        db.execute(
            """UPDATE tutors
               SET verified = 1,
                   badge_verified_student = ?,
                   badge_course_verified = ?,
                   badge_top_performer = ?,
                   badge_trusted_tutor = ?
               WHERE tutor_id = ?""",
            (
                1 if badge_flags.get("verified_student", True) else 0,
                1 if badge_flags.get("course_verified", True) else 0,
                1 if badge_flags.get("top_performer", False) else 0,
                1 if badge_flags.get("trusted_tutor", False) else 0,
                req["tutor_id"],
            ),
        )


def get_shareable_portfolio(db, tutor_id):
    tutor = db.fetch_one("SELECT * FROM tutors WHERE tutor_id = ?", (tutor_id,))
    if not tutor:
        return None
    owner = db.fetch_one("SELECT user_id, plan FROM users WHERE tutor_id = ?", (tutor_id,))
    subjects = db.fetch_all(
        """SELECT sub.subject_code, sub.subject_name
           FROM tutor_subjects ts JOIN subjects sub ON sub.subject_id = ts.subject_id
           WHERE ts.tutor_id = ? ORDER BY sub.subject_code""",
        (tutor_id,),
    )
    completed_sessions = db.fetch_one(
        "SELECT COUNT(*) AS n FROM sessions WHERE tutor_id = ? AND status = 'confirmed'",
        (tutor_id,),
    )["n"]
    reviews = db.fetch_all(
        """SELECT r.review_id, s.name AS student_name,
                  ROUND(AVG(rs.score), 1) AS avg_score
           FROM tutor_reviews r
           JOIN students s ON s.student_id = r.student_id
           JOIN tutor_review_scores rs ON rs.review_id = r.review_id
           WHERE r.tutor_id = ?
           GROUP BY r.review_id
           ORDER BY r.review_id DESC""",
        (tutor_id,),
    )
    avg_rating = round(sum(r["avg_score"] for r in reviews) / len(reviews), 2) if reviews else 4.9
    return {
        "tutor": tutor,
        "plan": owner["plan"] if owner else "free",
        "subjects": subjects,
        "completed_sessions": completed_sessions,
        "verified_hours": max(completed_sessions, 0),
        "reviews": reviews,
        "avg_rating": avg_rating,
    }


# ---------------------------------------------------------------------------
# Study Repository & Peer Study Rooms
# ---------------------------------------------------------------------------
def monthly_repo_views(db, user_id):
    month_prefix = datetime.now().strftime("%Y-%m")
    return db.fetch_one(
        "SELECT COUNT(DISTINCT resource_id) AS n FROM resource_views WHERE user_id = ? AND viewed_at LIKE ?",
        (user_id, f"{month_prefix}%"),
    )["n"]


def view_resource(db, user_id, resource_id):
    user = require_role(db, user_id, "member")
    res = db.fetch_one("SELECT * FROM study_resources WHERE resource_id = ? AND reported = 0", (resource_id,))
    if not res:
        raise AuthError("Study resource not found or hidden pending review.")
    plan = user.get("plan", "free")
    if not (has_study_pass(plan) or has_tutor_pro(plan)):
        already = db.fetch_one(
            "SELECT 1 FROM resource_views WHERE user_id = ? AND resource_id = ?",
            (user_id, resource_id),
        )
        if not already and monthly_repo_views(db, user_id) >= 5:
            raise AuthError("Free tier limit reached (5 items/month). Upgrade to Study Pass for unlimited repository access.")
    db.execute("INSERT INTO resource_views (user_id, resource_id) VALUES (?, ?)", (user_id, resource_id))
    return res


def publish_resource(db, user_id, course_code, university, title, resource_type, content, original_attested):
    user = require_role(db, user_id, "member")
    if not has_tutor_pro(user.get("plan", "free")):
        raise AuthError("Publishing to the Study Repository requires Tutor Pro.")
    if not original_attested:
        raise AuthError("You must attest that this is original work (no copyrighted textbooks or prof slides).")
    if not (course_code and title and content):
        raise AuthError("Course code, title, and content are required.")
    db.execute(
        """INSERT INTO study_resources
           (author_user_id, course_code, university, title, resource_type, content, original_attested)
           VALUES (?, ?, ?, ?, ?, ?, 1)""",
        (user_id, course_code.strip().upper(), university or "DLSU-D",
         title.strip(), resource_type, content.strip()),
    )


def monthly_peer_minutes(db, user_id):
    month_prefix = datetime.now().strftime("%Y-%m")
    return db.fetch_one(
        "SELECT COALESCE(SUM(minutes_used), 0) AS mins FROM peer_room_logs WHERE user_id = ? AND logged_at LIKE ?",
        (user_id, f"{month_prefix}%"),
    )["mins"]


def join_peer_room(db, user_id, room_id):
    user = require_role(db, user_id, "member")
    room = db.fetch_one("SELECT * FROM peer_rooms WHERE room_id = ?", (room_id,))
    if not room:
        raise AuthError("Peer study room not found.")
    if not has_study_pass(user.get("plan", "free")) and monthly_peer_minutes(db, user_id) >= 180:
        raise AuthError("Free tier limit reached (3 hours/month). Upgrade to Study Pass for unlimited peer study rooms.")
    db.execute("INSERT INTO peer_room_logs (user_id, room_id, minutes_used) VALUES (?, ?, 30)", (user_id, room_id))
    return room


def create_peer_room(db, user_id, course_code, university, title):
    require_role(db, user_id, "member")
    if not (course_code and title):
        raise AuthError("Course code and room title are required.")
    cur = db.execute(
        "INSERT INTO peer_rooms (creator_user_id, course_code, university, title) VALUES (?, ?, ?, ?)",
        (user_id, course_code.strip().upper(), university or "DLSU-D", title.strip()),
    )
    return cur.lastrowid


# ---------------------------------------------------------------------------
# Subscriptions & AGAPAY for Orgs
# ---------------------------------------------------------------------------
def switch_plan(db, user_id, plan_code):
    require_role(db, user_id, "member")
    if plan_code not in PLANS:
        raise AuthError("Invalid plan selected.")
    db.execute("UPDATE users SET plan = ? WHERE user_id = ?", (plan_code, user_id))


def list_org_events(db, user_id=None):
    events = [
        dict(r)
        for r in db.fetch_all(
            """SELECT e.*,
                      (SELECT COUNT(*) FROM org_registrations r WHERE r.event_id = e.event_id) AS registered_count,
                      (SELECT COUNT(*) FROM org_registrations r WHERE r.event_id = e.event_id AND r.attended = 1) AS attended_count
               FROM org_events e
               ORDER BY e.event_date ASC, e.start_time ASC"""
        )
    ]
    if user_id:
        my_regs = {
            r["event_id"]: r
            for r in db.fetch_all("SELECT * FROM org_registrations WHERE user_id = ?", (user_id,))
        }
        for e in events:
            e["my_reg"] = my_regs.get(e["event_id"])
    return events


def create_org_event(db, user_id, org_name, course_code, title, event_date, start_time, end_time):
    require_role(db, user_id, "member")
    if not (org_name and course_code and title and event_date and start_time and end_time):
        raise AuthError("All organization event fields are required.")
    db.execute(
        """INSERT INTO org_events
           (org_name, organizer_user_id, course_code, title, event_date, start_time, end_time, max_participants)
           VALUES (?, ?, ?, ?, ?, ?, ?, 40)""",
        (org_name.strip(), user_id, course_code.strip().upper(), title.strip(),
         event_date, start_time, end_time),
    )


def rsvp_org_event(db, user_id, event_id):
    require_role(db, user_id, "member")
    ev = db.fetch_one("SELECT * FROM org_events WHERE event_id = ?", (event_id,))
    if not ev:
        raise AuthError("Event not found.")
    count = db.fetch_one("SELECT COUNT(*) AS n FROM org_registrations WHERE event_id = ?", (event_id,))["n"]
    if count >= ev["max_participants"]:
        raise AuthError("This review session has reached its 40-participant capacity.")
    db.execute(
        "INSERT OR IGNORE INTO org_registrations (event_id, user_id, attended) VALUES (?, ?, 0)",
        (event_id, user_id),
    )


def check_in_org_event(db, user_id, event_id):
    require_role(db, user_id, "member")
    db.execute(
        "UPDATE org_registrations SET attended = 1 WHERE event_id = ? AND user_id = ?",
        (event_id, user_id),
    )
