# Shared pipeline + presentation helpers (used by the admin portal and the
# student/tutor portal). Coordinates src/; contains no matching logic.

# Main entry point for the TUGMA Streamlit web application.
# Handles the user interface and coordinates the different system components.
#
# This file contains NO mathematical logic. Every step of the pipeline
#   Data -> Sets -> Logic -> Relation -> Graph -> Matching
# is delegated to the corresponding module in src/.

import sqlite3
from collections import Counter
from datetime import time
from functools import lru_cache
from pathlib import Path

import matplotlib.pyplot as plt
import pandas as pd

from services.auth_service import (
    AuthError,
    PermissionDenied,
    get_user,
    list_accounts,
    require_role,
    set_account_active,
)
from services.migrations import DB_PATH, ensure_database
from src.database import Database
from src.sets import SetOperations
from src.scheduling import ScheduleManager
from src.logic import CompatibilityLogic
from src.relations import CompatibilityRelation
from src.graph import BipartiteGraph
from src.matching import CapacityMatcher
from src.visualization import TUGMAVisualizer


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
LANGUAGES = ["Filipino", "English"]


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def fmt_time(value):
    """Format a time object or HH:MM string as HH:MM."""
    return value if isinstance(value, str) else value.strftime("%H:%M")


def fmt_slot(slot):
    return (
        f"{slot['day'][:3]} "
        f"{fmt_time(slot['start_time'])}–{fmt_time(slot['end_time'])}"
    )


def slots_to_df(slots):
    return pd.DataFrame(
        [
            {
                "Day": s["day"],
                "Start": fmt_time(s["start_time"]),
                "End": fmt_time(s["end_time"]),
            }
            for s in slots
        ],
        columns=["Day", "Start", "End"],
    )


class Services:
    """Bundles the src/ components around ONE shared database connection.

    Connections are created per run and closed afterwards, because
    Streamlit may execute reruns on different threads.
    """

    def __init__(self):
        self.db = Database(DB_PATH)
        self.sets = SetOperations(self.db)
        self.schedules = ScheduleManager(self.db)
        self.logic = CompatibilityLogic(self.sets, self.schedules)

    def close(self):
        self.logic.close()


# ----------------------------------------------------------------------
# Pipeline: Data -> Sets -> Logic -> Relation -> Graph -> Matching
# ----------------------------------------------------------------------
NAME_PREFIXES = {"dela", "de", "del", "delos", "la", "san", "santa", "van", "von"}


def _split_name(full_name):
    """('Maria Angelica', 'Dela Cruz') from 'Maria Angelica Dela Cruz'."""
    tokens = full_name.split()
    if len(tokens) < 2:
        return [full_name], ""
    cut = len(tokens) - 1
    while cut > 1 and tokens[cut - 1].lower() in NAME_PREFIXES:
        cut -= 1
    return tokens[:cut], " ".join(tokens[cut:])


def short_names(people):
    """{id: 'A Bautista'} for [(id, full name)]. Only people who would end
    up with the same label get a longer one (initials, first name, then id)."""
    levels = {}
    for pid, full in people:
        given, surname = _split_name(full)
        levels[pid] = [
            f"{given[0][0]} {surname}".strip(),
            f"{''.join(g[0] for g in given)} {surname}".strip(),
            f"{given[0]} {surname}".strip(),
        ]
    labels = {pid: lv[0] for pid, lv in levels.items()}
    for depth in (1, 2):
        counts = Counter(labels.values())
        for pid in labels:
            if counts[labels[pid]] > 1:
                labels[pid] = levels[pid][depth]
    counts = Counter(labels.values())
    return {pid: (f"{l} ({pid})" if counts[l] > 1 else l) for pid, l in labels.items()}


@lru_cache(maxsize=8)
def run_pipeline(db_signature, capacity_mode, uniform_capacity, multi_subject=False):
    """Run the full pipeline. `db_signature` invalidates cached DB results."""
    svc = Services()

    try:
        builder = CompatibilityRelation(svc.logic)
        tutor_ids = builder.get_tutors()
        student_ids = builder.get_students()

        tutor_rows = svc.db.fetch_all(
            "SELECT tutor_id, name, grade_level, course, verified, capacity "
            "FROM tutors WHERE verified = 1 ORDER BY tutor_id"
        )
        student_rows = svc.db.fetch_all(
            "SELECT student_id, name, grade_level, course "
            "FROM students "
            "WHERE student_id IN (SELECT DISTINCT student_id FROM student_subjects) "
            "ORDER BY student_id"
        )

        # Set Theory: Subjects(t), Needs(s), languages
        tutors_df = pd.DataFrame(
            [
                {
                    "tutor_id": r["tutor_id"],
                    "name": r["name"],
                    "year": r["grade_level"],
                    "course": r["course"],
                    "verified": bool(r["verified"]),
                    "capacity": r["capacity"],
                    "subjects": ", ".join(
                        sorted(svc.sets.get_tutor_subjects(r["tutor_id"]))
                    ),
                    "languages": ", ".join(
                        sorted(svc.sets.get_tutor_languages(r["tutor_id"]))
                    ),
                }
                for r in tutor_rows
            ]
        )
        students_df = pd.DataFrame(
            [
                {
                    "student_id": r["student_id"],
                    "name": r["name"],
                    "year": r["grade_level"],
                    "course": r["course"],
                    "needs": ", ".join(
                        sorted(svc.sets.get_student_needs(r["student_id"]))
                    ),
                    "languages": ", ".join(
                        sorted(svc.sets.get_student_languages(r["student_id"]))
                    ),
                }
                for r in student_rows
            ]
        )

        # Predicate Logic: every pair in T x S, with explanations
        reports = [
            svc.logic.evaluate(t, s) for t in tutor_ids for s in student_ids
        ]

        # Relation R = {(t, s) | Compatible(t, s)}
        relation = builder.construct_relation()
        relation_set = set(relation)

        # Graph G = (T u S, E) — or (T u (S x Subject), E) when multi_subject=True
        base_student_labels = short_names([(r["student_id"], r["name"]) for r in student_rows])
        tutor_labels = short_names([(r["tutor_id"], r["name"]) for r in tutor_rows])

        if multi_subject:
            right_ids = [
                (s, subj)
                for s in student_ids
                for subj in sorted(svc.sets.get_student_needs(s))
            ]
            graph_relation = []
            for s, subj in right_ids:
                s_free = svc.schedules.get_student_free_slots(s)
                for t in tutor_ids:
                    if (t, s) not in relation_set:
                        continue
                    if subj not in svc.sets.get_tutor_subjects(t):
                        continue
                    t_slots = [
                        sl for sl in svc.schedules.get_tutor_available_slots(t)
                        if sl.get("subject_code") in (None, subj)
                    ]
                    if svc.sets.availability_intersection(s_free, t_slots):
                        graph_relation.append((t, (s, subj)))
            student_labels = {
                (s, subj): f"{base_student_labels.get(s, str(s))} ({subj})"
                for (s, subj) in right_ids
            }
        else:
            right_ids = student_ids
            graph_relation = relation
            student_labels = base_student_labels

        graph_builder = BipartiteGraph()
        graph = graph_builder.create_graph(tutor_ids, right_ids, graph_relation)
        verification = graph_builder.verify_graph()

        # Show people's names on the graph instead of T1, S1, ...
        for node in graph.nodes:
            labels = tutor_labels if node[0] == "tutor" else student_labels
            graph.nodes[node]["label"] = labels.get(node[1], str(node[1]))

        # Tutor capacity policy
        if capacity_mode == "uniform":
            capacities = {t: uniform_capacity for t in tutor_ids}
        else:
            capacities = {r["tutor_id"]: r["capacity"] for r in tutor_rows}

        # Capacity-constrained matching (each right-side node has capacity 1)
        if tutor_ids and right_ids:
            matcher = CapacityMatcher(graph, capacities)
            pairs = matcher.find_matching()
            unmatched_ids = matcher.get_unmatched_students()
            remaining = matcher.get_remaining_capacity()
        else:
            pairs, unmatched_ids = [], list(right_ids)
            remaining = dict(capacities)

        # Presentation details for each selected edge
        matches = []
        for t, right_node in sorted(pairs, key=lambda p: (p[1], p[0])):
            if multi_subject:
                s, subj = right_node
                shared = {subj}
                t_slots = [
                    sl for sl in svc.schedules.get_tutor_available_slots(t)
                    if sl.get("subject_code") in (None, subj)
                ]
            else:
                s = right_node
                subj = None
                shared = svc.sets.subject_intersection(
                    svc.sets.get_tutor_subjects(t),
                    svc.sets.get_student_needs(s),
                )
                t_slots = svc.schedules.get_tutor_available_slots(t)
            slots = svc.sets.availability_intersection(
                svc.schedules.get_student_free_slots(s),
                t_slots,
            )
            matches.append(
                {
                    "student_id": s,
                    "tutor_id": t,
                    "subject_code": subj,
                    "shared": sorted(shared),
                    "slots": slots,
                }
            )

        compatible_count = Counter(r_id for _, r_id in graph_relation)
        unmatched = [
            {
                "student_id": r_id[0] if multi_subject else r_id,
                "subject_code": r_id[1] if multi_subject else None,
                "has_compatible": compatible_count[r_id] > 0,
            }
            for r_id in unmatched_ids
        ]
        subject_names = {
            r["subject_code"]: r["subject_name"].title()
            for r in svc.db.fetch_all(
                "SELECT subject_code, subject_name FROM subjects"
            )
        }

        return {
            "tutor_ids": tutor_ids,
            "student_ids": student_ids,
            "tutors": tutors_df,
            "students": students_df,
            "reports": reports,
            "relation": relation,
            "graph": graph,
            "verification": verification,
            "capacities": capacities,
            "multi_subject": multi_subject,
            "right_ids": right_ids,
            "graph_relation": graph_relation,
            "pairs": pairs,
            "matches": matches,
            "unmatched": unmatched,
            "remaining": remaining,
            "subject_names": subject_names,
        }
    finally:
        svc.close()


SUBJECT_HINT = "Subjects"


def fmt12(value):
    """'14:30' or time -> '2:30 PM'."""
    if isinstance(value, str):
        hour, minute = map(int, value.split(":"))
    else:
        hour, minute = value.hour, value.minute
    suffix = "AM" if hour < 12 else "PM"
    return f"{(hour % 12) or 12}:{minute:02d} {suffix}"


def fmt_range(slot):
    return (
        f"{slot['day'][:3]} {fmt12(slot['start_time'])}"
        f"–{fmt12(slot['end_time'])}"
    )


def to_minutes(value):
    if isinstance(value, str):
        hour, minute = map(int, value.split(":"))
        return hour * 60 + minute
    return value.hour * 60 + value.minute


def _block_priority(text):
    """When blocks overlap, the most specific one is drawn: a booked session
    beats a class, and a class beats plain free time."""
    if text.startswith("Session"):
        return 10
    if text.startswith("Pending"):
        return 9
    if text in ("Free", "Available"):
        return 1
    return 5  # a class (subject code)


def timetable(blocks, label, column_labels=None):
    """Weekly grid (30-minute rows, Mon-Sat) as a styled table.

    blocks: dicts with day, start_time, end_time and optional 'text'.
    column_labels: optional {day name: header text}, e.g. {"Monday": "Mon 30"}.
    """
    rows = range(7 * 60, 17 * 60, 30)
    grid = {
        day: [
            max(
                (
                    b.get("text", label)
                    for b in blocks
                    if b["day"] == day
                    and to_minutes(b["start_time"]) < start + 30
                    and to_minutes(b["end_time"]) > start
                ),
                key=_block_priority,
                default="",
            )
            for start in rows
        ]
        for day in DAYS
    }
    df = pd.DataFrame(
        grid, index=[fmt12(f"{m // 60}:{m % 60:02d}") for m in rows]
    )
    if column_labels:
        df = df.rename(columns=column_labels)

    def color(cell):
        if not cell:
            return ""
        if cell.startswith("Session"):
            return "background-color: #dbeafe; color: #1e3a8a"
        if cell.startswith("Pending"):
            return "background-color: #fef3c7; color: #78350f"
        if cell in ("Free", "Available"):
            return "background-color: #d9f2e3; color: #14532d"
        return "background-color: #fde2e2; color: #7f1d1d"

    styler = df.style
    return (getattr(styler, "map", None) or styler.applymap)(color)