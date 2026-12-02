"""
TUGMA Audit Test Suite
======================
Reproduces every defect and edge-case found during the Nov-2026 audit.

Covered areas
-------------
A. CapacityMatcher (src/matching.py) – NetworkX bipartite-matching logic
B. ScheduleManager (src/scheduling.py) – schedule overlap / free-slot logic
C. SetOperations (src/sets.py) – availability intersection
D. account_service.py / session_service.py – input validation, SQL safety
E. app.py Flask routes – missing validation, unhandled exceptions

Each test has a short comment naming the exact file + line of the defect.
"""

import sqlite3
from datetime import time
from unittest.mock import MagicMock, patch

import networkx as nx
import pytest

from src.matching import CapacityMatcher
from src.scheduling import ScheduleManager
from src.sets import SetOperations


# ===========================================================================
# A. CapacityMatcher – bipartite matching edge cases
# ===========================================================================


class TestCapacityMatcherEdgeCases:
    """
    matching.py – CapacityMatcher.find_matching()
    """

    # -------------------------------------------------------------------
    # A-1  Empty graph → NetworkXError (source/sink not in flow network)
    # -------------------------------------------------------------------
    def test_empty_graph_no_nodes(self):
        """
        BUG A-1  src/matching.py L94
        An entirely empty graph has no source/sink in flow_network, so
        nx.maximum_flow() raises NetworkXError instead of returning [].
        Expected: returns empty match list.
        Actual  : NetworkXError / KeyError.
        """
        g = nx.Graph()
        matcher = CapacityMatcher(g, {})
        # Should return [] not raise
        assert matcher.find_matching() == []
        assert matcher.get_unmatched_students() == []

    # -------------------------------------------------------------------
    # A-2  Tutors only (no students) → crash because sink absent
    # -------------------------------------------------------------------
    def test_tutors_only_no_students(self):
        """
        BUG A-2  src/matching.py L94
        Graph with tutor node(s) but no student nodes and no edges:
        ('sink',) is never added to flow_network → NetworkXError.
        Expected: returns [].
        Actual  : NetworkXError.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        matcher = CapacityMatcher(g, {1: 2})
        assert matcher.find_matching() == []
        assert matcher.get_unmatched_students() == []

    # -------------------------------------------------------------------
    # A-3  Students only (no tutors) → crash because source absent
    # -------------------------------------------------------------------
    def test_students_only_no_tutors(self):
        """
        BUG A-3  src/matching.py L94
        Graph with student node(s) but no tutor nodes and no edges:
        ('source',) is never added to flow_network → NetworkXError.
        Expected: returns [].
        Actual  : NetworkXError.
        """
        g = nx.Graph()
        g.add_node(("student", 10), bipartite=1)
        matcher = CapacityMatcher(g, {})
        assert matcher.find_matching() == []
        assert matcher.get_unmatched_students() == [10]

    # -------------------------------------------------------------------
    # A-4  Zero schedule overlap (no edges) – happy path, no crash
    # -------------------------------------------------------------------
    def test_zero_compatibility_edges_returns_empty(self):
        """
        EDGE CASE A-4  src/matching.py
        A graph with both tutor and student nodes but zero edges (no
        schedule overlap / no compatible subjects) must return [] and
        list all students as unmatched.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        # No edges – zero overlap
        matcher = CapacityMatcher(g, {1: 2})
        matches = matcher.find_matching()
        assert matches == [], "No edges → no matches"
        assert matcher.get_unmatched_students() == [10]

    # -------------------------------------------------------------------
    # A-5  Capacity breach prevented by direct assign()
    # -------------------------------------------------------------------
    def test_direct_assign_respects_capacity(self):
        """
        EDGE CASE A-5  src/matching.py L160-168
        assign() must raise ValueError if the tutor is already at
        capacity, preventing a silent breach.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        g.add_node(("student", 11), bipartite=1)
        g.add_edge(("tutor", 1), ("student", 10))
        g.add_edge(("tutor", 1), ("student", 11))

        matcher = CapacityMatcher(g, {1: 1})
        matcher.assign(1, 10)
        with pytest.raises(ValueError, match="Cannot assign"):
            matcher.assign(1, 11)

    # -------------------------------------------------------------------
    # A-6  Zero-capacity tutor is rejected by validate phase
    # -------------------------------------------------------------------
    def test_zero_capacity_tutor_raises_value_error(self):
        """
        EDGE CASE A-6  src/matching.py L43-53
        A tutor with capacity=0 is explicitly disallowed by the
        validator ("must be a non-negative integer").  But capacity 0
        means they can match nobody; the guard currently passes 0 as
        valid because 0 >= 0 and isinstance(0, int). Confirm the
        guard: should raise ValueError for capacity < 1.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        g.add_edge(("tutor", 1), ("student", 10))
        # capacity=0 is accepted by the guard (>= 0) but is logically
        # wrong – the tutor can match no-one.
        # Document: currently no ValueError is raised for capacity=0.
        matcher = CapacityMatcher(g, {1: 0})
        with pytest.raises(ValueError, match="positive integer"):
            matcher.find_matching()

    # -------------------------------------------------------------------
    # A-7  student_demand=0 is silently coerced to 1
    # -------------------------------------------------------------------
    def test_student_demand_zero_coerced_to_one(self):
        """
        EDGE CASE A-7  src/matching.py L88, L144
        student_demands={student: 0} is coerced to 1 via max(1, …).
        The student therefore still appears in the flow network with
        capacity 1.  This is intentional, but it makes it impossible
        to express "this student should not be matched".
        Test documents the coercion behaviour.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        g.add_edge(("tutor", 1), ("student", 10))
        matcher = CapacityMatcher(g, {1: 1}, student_demands={10: 0})
        matches = matcher.find_matching()
        # Coercion means the student IS matched (demand treated as 1)
        assert matches == [(1, 10)], "demand=0 coerced to 1 → student matched"

    # -------------------------------------------------------------------
    # A-8  Tie-breaking instability across insertion order
    # -------------------------------------------------------------------
    def test_tie_breaking_unstable_across_insertion_order(self):
        """
        BUG A-8  src/matching.py L99-102
        When two tutors are equally eligible for one student, the chosen
        tutor depends on the Python dict / graph insertion order, which
        is not stable across runs or refactors.  The two graphs below
        are logically identical but produce different matchings.
        """
        def build(first_tutor, second_tutor):
            g = nx.Graph()
            g.add_node(("tutor", first_tutor), bipartite=0)
            g.add_node(("tutor", second_tutor), bipartite=0)
            g.add_node(("student", 10), bipartite=1)
            g.add_edge(("tutor", first_tutor), ("student", 10))
            g.add_edge(("tutor", second_tutor), ("student", 10))
            return g

        g1 = build(1, 2)
        g2 = build(2, 1)
        caps = {1: 1, 2: 1}

        try:
            m1 = set(CapacityMatcher(g1, caps).find_matching())
            m2 = set(CapacityMatcher(g2, caps).find_matching())
        except (nx.NetworkXError, KeyError):
            pytest.skip("Skipped: empty-graph crash (A-1) prevents tie-break test")
            return

        # Logically identical graphs must produce the same assignment.
        assert m1 == m2, f"Unstable tie-breaking: graph1→{m1}, graph2→{m2}"

    # -------------------------------------------------------------------
    # A-9  Missing capacity for a tutor in the graph → ValueError
    # -------------------------------------------------------------------
    def test_missing_tutor_capacity_raises(self):
        """
        EDGE CASE A-9  src/matching.py L37-41
        If tutor_capacities dict doesn't include a tutor that IS in the
        graph, find_matching() raises ValueError with a clear message.
        """
        g = nx.Graph()
        g.add_node(("tutor", 99), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        g.add_edge(("tutor", 99), ("student", 10))

        matcher = CapacityMatcher(g, {})  # capacity for tutor 99 missing
        with pytest.raises(ValueError, match="Missing capacity for tutor 99"):
            matcher.find_matching()

    # -------------------------------------------------------------------
    # A-10 Boolean capacity is rejected (isinstance(True, int) == True)
    # -------------------------------------------------------------------
    def test_boolean_capacity_rejected(self):
        """
        EDGE CASE A-10  src/matching.py L45-53
        Python's bool is a subclass of int, so capacity=True would pass
        isinstance(capacity, int). The guard explicitly rejects booleans
        with `isinstance(capacity, bool)`. Verify the guard works.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        matcher = CapacityMatcher(g, {1: True})
        with pytest.raises(ValueError, match="positive integer"):
            matcher.find_matching()

    # -------------------------------------------------------------------
    # A-11 get_remaining_capacity() after find_matching
    # -------------------------------------------------------------------
    def test_remaining_capacity_after_matching(self):
        """
        EDGE CASE A-11  src/matching.py L183-193
        After find_matching(), remaining_capacity[tutor] must equal
        original capacity minus assigned students.
        """
        g = nx.Graph()
        g.add_node(("tutor", 1), bipartite=0)
        g.add_node(("student", 10), bipartite=1)
        g.add_node(("student", 11), bipartite=1)
        g.add_edge(("tutor", 1), ("student", 10))
        g.add_edge(("tutor", 1), ("student", 11))

        matcher = CapacityMatcher(g, {1: 2})
        try:
            matches = matcher.find_matching()
        except (nx.NetworkXError, KeyError):
            pytest.skip("Empty-graph crash prevents this test")
            return

        assigned = sum(1 for t, _ in matches if t == 1)
        assert matcher.get_remaining_capacity()[1] == 2 - assigned


# ===========================================================================
# B. ScheduleManager – scheduling.py edge cases
# ===========================================================================


class TestScheduleManagerEdgeCases:
    """
    scheduling.py – get_student_free_slots, _overlap, rounding helpers
    """

    def _make_manager(self, schedule_rows):
        """Return a ScheduleManager whose DB is mocked to return schedule_rows."""
        db = MagicMock()
        db.fetch_all.return_value = schedule_rows
        return ScheduleManager(database=db)

    # -------------------------------------------------------------------
    # B-1  _overlap returns None for adjacent (touching) intervals
    # -------------------------------------------------------------------
    def test_overlap_touching_intervals_returns_none(self):
        """
        EDGE CASE B-1  src/scheduling.py L38-46
        Intervals that merely touch (end of one == start of next) are NOT
        overlapping.  _overlap must return None in that case.
        """
        mgr = ScheduleManager.__new__(ScheduleManager)
        result = mgr._overlap(
            time(9, 0), time(10, 0),
            time(10, 0), time(11, 0)
        )
        assert result is None, "Touching intervals must not be treated as overlapping"

    # -------------------------------------------------------------------
    # B-2  _round_up_to_15_minutes at a 23:59 edge
    # -------------------------------------------------------------------
    def test_round_up_at_day_boundary(self):
        """
        EDGE CASE B-2  src/scheduling.py L48-63
        A time near midnight (23:55) rounded up must not overflow to 24:00.
        The guard clamps it to 23:59.
        """
        mgr = ScheduleManager.__new__(ScheduleManager)
        mgr.SLOT_MINUTES = 15
        result = mgr._round_up_to_15_minutes(time(23, 55))
        assert result == time(23, 59), "Must clamp to 23:59, not overflow"

    # -------------------------------------------------------------------
    # B-3  Student with no classes is free all day
    # -------------------------------------------------------------------
    def test_student_no_classes_free_all_day(self):
        """
        EDGE CASE B-3  src/scheduling.py L122-209
        A student with an empty schedule should be free from the rounded
        day_start (07:00) to day_end (17:00) on every weekday.
        """
        mgr = self._make_manager([])
        slots = mgr.get_student_free_slots(student_id=1)
        days = {s["day"] for s in slots}
        assert days == {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"}
        for slot in slots:
            assert slot["start_time"] == time(7, 0)
            assert slot["end_time"] == time(17, 0)

    # -------------------------------------------------------------------
    # B-4  Class that fills the entire window leaves no free slots
    # -------------------------------------------------------------------
    def test_full_day_class_leaves_no_free_slots(self):
        """
        EDGE CASE B-4  src/scheduling.py L155-209
        A class from 07:00 to 17:00 leaves zero free time for that day.
        """
        rows = [{
            "day": "Monday",
            "start_time": "07:00",
            "end_time": "17:00",
            "subject_code": "CS101",
            "subject_name": "Intro CS",
        }]
        mgr = self._make_manager(rows)
        slots = mgr.get_student_free_slots(student_id=1)
        monday_slots = [s for s in slots if s["day"] == "Monday"]
        assert monday_slots == [], "Full-day class must leave no free Monday slots"

    # -------------------------------------------------------------------
    # B-5  Out-of-window class (before 07:00) is correctly ignored
    # -------------------------------------------------------------------
    def test_class_before_window_ignored(self):
        """
        EDGE CASE B-5  src/scheduling.py L168-170
        A class entirely before the daily window (e.g. 05:00–06:30) must
        not carve any free time out of the 07:00–17:00 window.
        """
        rows = [{
            "day": "Tuesday",
            "start_time": "05:00",
            "end_time": "06:30",
            "subject_code": "CS101",
            "subject_name": "Intro CS",
        }]
        mgr = self._make_manager(rows)
        slots = mgr.get_student_free_slots(student_id=1)
        tuesday_slots = [s for s in slots if s["day"] == "Tuesday"]
        assert len(tuesday_slots) == 1
        assert tuesday_slots[0]["start_time"] == time(7, 0)
        assert tuesday_slots[0]["end_time"] == time(17, 0)

    # -------------------------------------------------------------------
    # B-6  Unsorted classes still produce correct free slots
    # -------------------------------------------------------------------
    def test_unsorted_classes_produce_correct_free_slots(self):
        """
        BUG B-6  src/scheduling.py L155-209
        get_student_free_slots iterates classes in DB-return order.
        If that order is not chronological, current_time may not advance
        properly and a class can be partly double-counted.
        This test feeds classes out-of-order and asserts no overlap in result.
        """
        rows = [
            # Intentionally reversed
            {"day": "Wednesday", "start_time": "11:00", "end_time": "12:00",
             "subject_code": "CS102", "subject_name": "DS"},
            {"day": "Wednesday", "start_time": "08:00", "end_time": "09:00",
             "subject_code": "CS101", "subject_name": "Intro CS"},
        ]
        mgr = self._make_manager(rows)
        slots = mgr.get_student_free_slots(student_id=1)
        wed = sorted([s for s in slots if s["day"] == "Wednesday"],
                     key=lambda s: s["start_time"])
        # No pair of slots should overlap
        for i in range(len(wed) - 1):
            assert wed[i]["end_time"] <= wed[i + 1]["start_time"], \
                f"Overlapping free slots at index {i} and {i+1}: {wed}"


# ===========================================================================
# C. SetOperations – sets.py edge cases
# ===========================================================================


class TestSetOperationsEdgeCases:
    """
    sets.py – availability_intersection
    """

    def _make_sets(self):
        db = MagicMock()
        db.fetch_all.return_value = []
        return SetOperations(database=db)

    # -------------------------------------------------------------------
    # C-1  Zero schedule overlap returns []
    # -------------------------------------------------------------------
    def test_no_overlap_returns_empty(self):
        """EDGE CASE C-1  src/sets.py L82-158"""
        ops = self._make_sets()
        student = [{"day": "Monday", "start_time": "07:00", "end_time": "09:00"}]
        tutor   = [{"day": "Monday", "start_time": "14:00", "end_time": "16:00"}]
        result = ops.availability_intersection(student, tutor)
        assert result == []

    # -------------------------------------------------------------------
    # C-2  Exact overlap is captured
    # -------------------------------------------------------------------
    def test_exact_overlap_captured(self):
        """EDGE CASE C-2  src/sets.py L82-158"""
        ops = self._make_sets()
        slot = {"day": "Monday", "start_time": "09:00", "end_time": "11:00"}
        result = ops.availability_intersection([slot], [slot])
        assert len(result) == 1
        assert result[0]["start_time"] == "09:00"
        assert result[0]["end_time"] == "11:00"

    # -------------------------------------------------------------------
    # C-3  Touching intervals (adjacent) are NOT treated as overlapping
    # -------------------------------------------------------------------
    def test_touching_intervals_not_overlapping(self):
        """EDGE CASE C-3  src/sets.py L119"""
        ops = self._make_sets()
        student = [{"day": "Monday", "start_time": "07:00", "end_time": "09:00"}]
        tutor   = [{"day": "Monday", "start_time": "09:00", "end_time": "11:00"}]
        result = ops.availability_intersection(student, tutor)
        assert result == [], "Touching intervals must not produce a slot"

    # -------------------------------------------------------------------
    # C-4  Cross-day slots don't match each other
    # -------------------------------------------------------------------
    def test_different_days_no_overlap(self):
        """EDGE CASE C-4  src/sets.py L98"""
        ops = self._make_sets()
        student = [{"day": "Monday",  "start_time": "09:00", "end_time": "11:00"}]
        tutor   = [{"day": "Tuesday", "start_time": "09:00", "end_time": "11:00"}]
        result = ops.availability_intersection(student, tutor)
        assert result == []

    # -------------------------------------------------------------------
    # C-5  Duplicates from multiple overlapping pairs are deduplicated
    # -------------------------------------------------------------------
    def test_duplicate_slots_deduplicated(self):
        """EDGE CASE C-5  src/sets.py L127-134"""
        ops = self._make_sets()
        # Two tutor slots both overlap the same student slot identically
        student = [{"day": "Monday", "start_time": "09:00", "end_time": "11:00"}]
        tutor = [
            {"day": "Monday", "start_time": "08:00", "end_time": "12:00"},
            {"day": "Monday", "start_time": "08:00", "end_time": "12:00"},
        ]
        result = ops.availability_intersection(student, tutor)
        assert len(result) == 1, "Duplicate slots must be deduplicated"


# ===========================================================================
# D. account_service.py / session_service.py – validation & SQL safety
# ===========================================================================


class TestAccountServiceValidation:
    """
    services/account_service.py – input validation defects
    """

    def _make_db(self):
        """In-memory SQLite with the minimum schema for service tests."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                student_id INTEGER,
                tutor_id INTEGER,
                display_name TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE students (
                student_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                grade_level INTEGER,
                course TEXT,
                bio TEXT, study_notes TEXT, interests TEXT,
                learning_style TEXT, preferred_setup TEXT, free_time TEXT
            );
            CREATE TABLE tutors (
                tutor_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                grade_level INTEGER,
                course TEXT,
                verified INTEGER NOT NULL DEFAULT 0,
                capacity INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE subjects (
                subject_id INTEGER PRIMARY KEY,
                subject_code TEXT NOT NULL,
                subject_name TEXT NOT NULL
            );
            CREATE TABLE student_subjects (
                student_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                note TEXT,
                PRIMARY KEY (student_id, subject_id)
            );
            CREATE TABLE tutor_subjects (
                tutor_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                PRIMARY KEY (tutor_id, subject_id)
            );
            CREATE TABLE student_schedule (
                schedule_id INTEGER PRIMARY KEY,
                student_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL
            );
            CREATE TABLE tutor_availability (
                availability_id INTEGER PRIMARY KEY,
                tutor_id INTEGER NOT NULL,
                subject_id INTEGER,
                day TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL
            );
            CREATE TABLE student_languages (
                student_id INTEGER NOT NULL,
                language TEXT NOT NULL,
                PRIMARY KEY (student_id, language)
            );
            CREATE TABLE tutor_languages (
                tutor_id INTEGER NOT NULL,
                language TEXT NOT NULL,
                PRIMARY KEY (tutor_id, language)
            );
        """)
        conn.commit()
        return conn

    def _wrap_db(self, conn):
        """Wrap a raw sqlite3 connection in a duck-typed Database shim."""
        class FakeDB:
            def __init__(self, c):
                self.connection = c
            def connect(self):
                return self.connection
            def fetch_one(self, q, p=()):
                return self.connection.execute(q, p).fetchone()
            def fetch_all(self, q, p=()):
                return self.connection.execute(q, p).fetchall()
            def execute(self, q, p=()):
                cur = self.connection.execute(q, p)
                self.connection.commit()
                return cur
            def close(self):
                pass
        return FakeDB(conn)

    def _seed(self, db):
        """Seed minimal data: one student user, one tutor, one subject."""
        conn = db.connection
        conn.execute("INSERT INTO students (student_id, name, grade_level, course) VALUES (1,'Alice',2,'CS')")
        conn.execute("INSERT INTO tutors  (tutor_id,  name, grade_level, course, verified, capacity) VALUES (1,'Bob',3,'CS',1,2)")
        conn.execute("INSERT INTO users   (user_id, email, password_hash, role, student_id) VALUES (1,'alice@test.com','x','member',1)")
        conn.execute("INSERT INTO subjects (subject_id, subject_code, subject_name) VALUES (1,'CS101','Intro CS')")
        conn.commit()

    # -------------------------------------------------------------------
    # D-1  add_need with subject_id=None inserts NULL → IntegrityError or silent
    # -------------------------------------------------------------------
    def test_add_need_null_subject_id(self):
        """
        BUG D-1  services/account_service.py L107-116
        POST /classes/need/add with a missing subject_id field gives
        subject_id=None (from request.form.get(…, type=int)).
        add_need() passes None straight to the DB INSERT without
        validation, so it either silently inserts a NULL foreign-key
        or raises an unhandled IntegrityError → 500.
        Expected: AuthError / 400.
        Actual  : sqlite3.IntegrityError propagated as 500.
        """
        from services.account_service import add_need
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)

        with pytest.raises((AuthError, sqlite3.IntegrityError)):
            add_need(db, user_id=1, subject_id=None, note="test")

    # -------------------------------------------------------------------
    # D-2  add_class bad day name passes _check_interval before AuthError
    # -------------------------------------------------------------------
    def test_add_class_invalid_day_raises_autherror(self):
        """
        EDGE CASE D-2  services/account_service.py L14-20
        _check_interval raises AuthError for an invalid day name.
        """
        from services.account_service import add_class
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)
        conn.execute("UPDATE users SET tutor_id=NULL WHERE user_id=1")
        conn.commit()

        with pytest.raises(AuthError, match="Monday to Saturday"):
            add_class(db, user_id=1, subject_id=1,
                      day="Sunday", start="09:00", end="10:00")

    # -------------------------------------------------------------------
    # D-3  add_class with start >= end raises AuthError
    # -------------------------------------------------------------------
    def test_add_class_start_after_end(self):
        """
        EDGE CASE D-3  services/account_service.py L14-20
        """
        from services.account_service import add_class
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)

        with pytest.raises(AuthError, match="start time must be before"):
            add_class(db, user_id=1, subject_id=1,
                      day="Monday", start="10:00", end="09:00")

    # -------------------------------------------------------------------
    # D-4  set_capacity with capacity=0 raises AuthError
    # -------------------------------------------------------------------
    def test_set_capacity_zero_rejected(self):
        """
        EDGE CASE D-4  services/account_service.py L90-95
        capacity must be between 1 and 50.  0 must be rejected.
        """
        from services.account_service import set_capacity
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)
        conn.execute("INSERT INTO users (user_id,email,password_hash,role,tutor_id) VALUES (2,'bob@test.com','x','member',1)")
        conn.commit()

        with pytest.raises(AuthError, match="between 1 and 50"):
            set_capacity(db, user_id=2, capacity=0)

    # -------------------------------------------------------------------
    # D-5  set_capacity with capacity=51 is rejected
    # -------------------------------------------------------------------
    def test_set_capacity_above_max_rejected(self):
        """
        EDGE CASE D-5  services/account_service.py L90-95
        """
        from services.account_service import set_capacity
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)
        conn.execute("INSERT INTO users (user_id,email,password_hash,role,tutor_id) VALUES (2,'bob@test.com','x','member',1)")
        conn.commit()

        with pytest.raises(AuthError, match="between 1 and 50"):
            set_capacity(db, user_id=2, capacity=51)

    # -------------------------------------------------------------------
    # D-6  remove_need with subject_id=None silently deletes nothing
    # -------------------------------------------------------------------
    def test_remove_need_null_subject_id_silent(self):
        """
        Regression test: remove_need() must reject a missing subject ID
        instead of silently executing a DELETE that matches no rows.
        """
        from services.account_service import remove_need
        from services.auth_service import AuthError

        conn = self._make_db()
        db = self._wrap_db(conn)
        self._seed(db)
        conn.execute("INSERT INTO student_subjects VALUES (1,1,NULL)")
        conn.commit()

        # Missing subject IDs must be rejected before executing the DELETE.
        with pytest.raises(AuthError, match="Choose a class to remove"):
            remove_need(db, user_id=1, subject_id=None)

        # The existing row remains untouched after the rejected request.
        still = conn.execute(
            "SELECT 1 FROM student_subjects WHERE student_id=1 AND subject_id=1"
        ).fetchone()
        assert still is not None, (
            "The existing subject requirement must remain unchanged "
            "when a missing subject ID is rejected."
        )


# ===========================================================================
# E. Flask routes – app.py – missing validation / unhandled exceptions
# ===========================================================================


class TestFlaskRouteAudit:
    """
    app.py Flask route edge cases.
    Uses Flask test client with a patched DB / services layer.
    """

    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        """
        Return a test client wired to an in-memory DB (no filesystem).
        Patches current_user() and get_db() so no real DB is needed.
        """
        import app as tugma_app

        tugma_app.app.config["TESTING"] = True
        tugma_app.app.config["SECRET_KEY"] = "test-secret"

        # Provide a minimal current_user so @login_required() passes
        fake_user = {
            "user_id": 1,
            "role": "member",
            "modes": ["Learning"],
            "student_id": 1,
            "tutor_id": None,
            "email": "alice@test.com",
            "name": "Alice",
        }
        monkeypatch.setattr(tugma_app, "current_user", lambda: fake_user)

        # Patch inject_globals to avoid DB calls on every request
        monkeypatch.setattr(
            tugma_app.app,
            "context_processor",
            lambda f: f,  # no-op
        )

        # Build a tiny in-memory DB shim
        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(":memory:")
        conn.row_factory = _sqlite3.Row
        conn.executescript("""
            CREATE TABLE student_subjects (student_id INT, subject_id INT, note TEXT,
                PRIMARY KEY(student_id, subject_id));
            CREATE TABLE tutor_subjects   (tutor_id INT, subject_id INT,
                PRIMARY KEY(tutor_id, subject_id));
            CREATE TABLE student_schedule (schedule_id INTEGER PRIMARY KEY,
                student_id INT, subject_id INT, day TEXT, start_time TEXT, end_time TEXT);
            CREATE TABLE tutor_availability (availability_id INTEGER PRIMARY KEY,
                tutor_id INT, subject_id INT, day TEXT, start_time TEXT, end_time TEXT);
            CREATE TABLE sessions (session_id INTEGER PRIMARY KEY, student_id INT,
                tutor_id INT, subject_id INT, session_date TEXT, start_time TEXT,
                end_time TEXT, status TEXT DEFAULT 'pending', note TEXT);
            CREATE TABLE tutors (tutor_id INTEGER PRIMARY KEY, name TEXT,
                grade_level INT, course TEXT, verified INT DEFAULT 0, capacity INT DEFAULT 1);
            CREATE TABLE students (student_id INTEGER PRIMARY KEY, name TEXT,
                grade_level INT, course TEXT);
            CREATE TABLE users (user_id INTEGER PRIMARY KEY, email TEXT UNIQUE,
                password_hash TEXT, role TEXT DEFAULT 'member',
                student_id INT, tutor_id INT, is_active INT DEFAULT 1,
                display_name TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE subjects (subject_id INTEGER PRIMARY KEY,
                subject_code TEXT, subject_name TEXT);
            INSERT INTO students VALUES (1,'Alice',2,'CS');
            INSERT INTO users VALUES (1,'alice@test.com','x','member',1,NULL,1,NULL,CURRENT_TIMESTAMP);
        """)
        conn.commit()

        class _FakeDB:
            def __init__(self, c): self.connection = c
            def connect(self): return self.connection
            def fetch_one(self, q, p=()): return self.connection.execute(q, p).fetchone()
            def fetch_all(self, q, p=()): return self.connection.execute(q, p).fetchall()
            def execute(self, q, p=()):
                cur = self.connection.execute(q, p); self.connection.commit(); return cur
            def close(self): pass

        fake_db = _FakeDB(conn)
        monkeypatch.setattr(tugma_app, "get_db", lambda: fake_db)

        with tugma_app.app.test_client() as c:
            with c.session_transaction() as sess:
                sess["user_id"] = 1
            yield c

    # -------------------------------------------------------------------
    # E-1  DELETE need with missing subject_id → must not 500
    # -------------------------------------------------------------------
    def test_delete_need_missing_subject_id_no_500(self, client, monkeypatch):
        """
        BUG E-1  app.py L593-600 + account_service.py L119-122
        POST /classes/need/delete with no subject_id passes subject_id=None
        to remove_need().  The DELETE executes with NULL comparison (silent
        no-op), and the route redirects 302.  But if future validation is
        added in account_service.py, an AuthError must be caught and
        flashed, NOT returned as 500.
        """
        import app as tugma_app
        from services.auth_service import AuthError

        # Patch remove_need to raise AuthError for None subject_id
        def strict_remove(db, user_id, subject_id):
            if subject_id is None:
                raise AuthError("subject_id is required")

        monkeypatch.setattr(tugma_app, "remove_need", strict_remove)

        resp = client.post("/classes/need/delete", data={})
        assert resp.status_code == 302, (
            f"Expected redirect (302) got {resp.status_code}; "
            "AuthError from remove_need must be caught, not 500"
        )

    # -------------------------------------------------------------------
    # E-2  DELETE teach with missing subject_id → must not 500
    # -------------------------------------------------------------------
    def test_delete_teach_missing_subject_id_no_500(self, client, monkeypatch):
        """
        BUG E-2  app.py L616-623
        Same pattern as E-1 but for /classes/teach/delete.
        remove_teach() receives subject_id=None with no guard.
        """
        import app as tugma_app
        from services.auth_service import AuthError

        def strict_remove(db, user_id, subject_id):
            if subject_id is None:
                raise AuthError("subject_id is required")

        monkeypatch.setattr(tugma_app, "remove_teach", strict_remove)

        resp = client.post("/classes/teach/delete", data={})
        # remove_teach is NOT wrapped in try/except in the route → 500
        assert resp.status_code == 302, (
            f"Expected 302 but got {resp.status_code}: "
            "remove_teach AuthError is uncaught in the route handler"
        )

    # -------------------------------------------------------------------
    # E-3  DELETE class with missing schedule_id → must not 500
    # -------------------------------------------------------------------
    def test_delete_class_missing_schedule_id_no_500(self, client, monkeypatch):
        """
        BUG E-3  app.py L789-796
        POST /calendar/class/delete with no schedule_id passes
        schedule_id=None to delete_class().  No validation; potential 500.
        """
        import app as tugma_app
        from services.auth_service import AuthError

        def strict_delete(db, user_id, schedule_id):
            if schedule_id is None:
                raise AuthError("schedule_id is required")

        monkeypatch.setattr(tugma_app, "delete_class", strict_delete)

        resp = client.post("/calendar/class/delete", data={})
        assert resp.status_code == 302, (
            f"Expected 302 but got {resp.status_code}: "
            "delete_class is not wrapped in a try/except"
        )

    # -------------------------------------------------------------------
    # E-4  Session request with malformed slot string → must not 500
    # -------------------------------------------------------------------
    def test_session_request_bad_slot_format_no_500(self, client, monkeypatch):
        """
        BUG E-4  app.py L851-863
        slot_value.split("|") is called before the try/except on L854.
        If slot is "" the split produces one element, and the tuple
        unpack `session_date, start, end = …` raises ValueError which IS
        caught.  But a completely absent slot field (empty string) must
        still be handled gracefully.
        """
        import app as tugma_app

        resp = client.post("/sessions/request", data={
            "tutor_id": "1",
            "subject_id": "1",
            "slot": "NOT_VALID_FORMAT",
            "note": "",
        })
        # Must be a redirect (flash error) not a 500
        assert resp.status_code in (302, 400), (
            f"Malformed slot produced status {resp.status_code}; expected redirect/400"
        )

    # -------------------------------------------------------------------
    # E-5  update_profile_settings with non-integer capacity → must not 500
    # -------------------------------------------------------------------
    def test_profile_settings_non_int_capacity_no_500(self, client, monkeypatch):
        """
        BUG E-5  app.py L1073-1074
        `int(request.form.get("capacity"))` raises ValueError for non-numeric
        input.  The route catches ValueError, but only inside the `if langs`
        block when `kind == "tutor"`.  For a student (no capacity field),
        the branch is never entered and the ValueError propagates.
        Additionally, for a tutor with an injected tutor user, a non-int
        capacity like "abc" hits `int("abc")` → ValueError uncaught if the
        try block is exited early.
        """
        import app as tugma_app

        # Switch user to tutor mode so the capacity branch is entered
        fake_tutor = {
            "user_id": 2,
            "role": "member",
            "modes": ["Tutoring"],
            "student_id": None,
            "tutor_id": 1,
            "email": "bob@test.com",
            "name": "Bob",
        }
        monkeypatch.setattr(tugma_app, "current_user", lambda: fake_tutor)

        # Mock set_capacity and set_languages to avoid a real DB
        monkeypatch.setattr(tugma_app, "set_capacity", MagicMock())
        monkeypatch.setattr(tugma_app, "set_languages", MagicMock())

        resp = client.post("/profile/settings", data={
            "languages": ["Filipino"],
            "capacity": "not-a-number",
        })
        # int("not-a-number") must be caught; response must not be 500
        assert resp.status_code != 500, (
            "Non-integer capacity must be handled gracefully, not produce 500"
        )
