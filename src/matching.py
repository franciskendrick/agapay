# Implements the capacity-constrained matching algorithm.
# Attempts to maximize the number of students accommodated
# while respecting tutor capacity.


import networkx as nx


class CapacityMatcher:
    def __init__(self, graph, tutor_capacities, student_demands=None):
        self.graph = graph
        self.tutor_capacities = dict(tutor_capacities)
        self.student_demands = dict(student_demands) if student_demands is not None else {}
        self.assignments = []
        self.unmatched_students = []
        self.remaining_capacity = dict(tutor_capacities)

    def find_matching(self):
        """Find a maximum-cardinality matching using maximum flow."""
        self.assignments = []
        self.unmatched_students = []

        tutor_nodes = [
            node for node, data in self.graph.nodes(data=True)
            if data.get("bipartite") == 0
        ]

        student_nodes = [
            node for node, data in self.graph.nodes(data=True)
            if data.get("bipartite") == 1
        ]

        # Canonical ordering makes equal-cardinality solutions reproducible,
        # independent of the order in which nodes/edges were inserted.
        tutor_nodes.sort(key=lambda node: str(node[1]))
        student_nodes.sort(key=lambda node: str(node[1]))
        tutor_ids = {node[1] for node in tutor_nodes}
        student_ids = {node[1] for node in student_nodes}

        # Validate capacities before running the algorithm.
        for tutor_id in tutor_ids:
            if tutor_id not in self.tutor_capacities:
                raise ValueError(
                    f"Missing capacity for tutor {tutor_id}."
                )

            capacity = self.tutor_capacities[tutor_id]

            if (
                not isinstance(capacity, int)
                or isinstance(capacity, bool)
                or capacity < 1
            ):
                raise ValueError(
                    f"Capacity for tutor {tutor_id} "
                    "must be a positive integer."
                )

        # Empty partitions cannot carry flow. Return a valid empty result
        # instead of asking NetworkX to solve a network missing source/sink.
        if not tutor_nodes or not student_nodes:
            self.unmatched_students = sorted(student_ids, key=str)
            self.remaining_capacity = dict(self.tutor_capacities)
            return []

        source = ("source",)
        sink = ("sink",)
        flow_network = nx.DiGraph()

        # Source -> Tutor: tutor capacity.
        for tutor_node in tutor_nodes:
            tutor_id = tutor_node[1]
            flow_network.add_edge(
                source,
                tutor_node,
                capacity=self.tutor_capacities[tutor_id]
            )

        # Tutor -> Student: one unit for each compatible pair.
        for tutor_node, student_node in sorted(
            self.graph.edges(),
            key=lambda edge: (str(edge[0][1]), str(edge[1][1])),
        ):
            if tutor_node[0] == "student":
                tutor_node, student_node = student_node, tutor_node

            if (
                tutor_node[0] != "tutor"
                or student_node[0] != "student"
            ):
                raise ValueError(
                    "The graph contains an invalid bipartite edge."
                )

            flow_network.add_edge(
                tutor_node, student_node, capacity=1
            )

        # Student -> Sink: up to the student's needed subjects (default 1).
        for student_node in student_nodes:
            student_id = student_node[1]
            demand = max(1, int(self.student_demands.get(student_id, 1)))
            flow_network.add_edge(
                student_node, sink, capacity=demand
            )

        # Calculate the maximum possible number of assignments.
        _, flow = nx.maximum_flow(
            flow_network, source, sink
        )

        # Store the assignments represented by positive flow.
        for tutor_node in tutor_nodes:
            for student_node in sorted(
                self.graph.neighbors(tutor_node), key=lambda node: str(node[1])
            ):
                if flow[tutor_node].get(student_node, 0) == 1:
                    self.assign(tutor_node[1], student_node[1])

        # Students who did not receive an assignment.
        assigned_students = {
            student_id for _, student_id in self.assignments
        }

        self.unmatched_students = sorted(
            (student_id for student_id in student_ids
             if student_id not in assigned_students),
            key=str,
        )
        self.assignments.sort(key=lambda pair: (str(pair[1]), str(pair[0])))
        self.remaining_capacity = self.get_remaining_capacity()

        return self.get_matches()

    def can_assign(self, tutor, student):
        """Check compatibility and current capacity constraints."""
        tutor_node = ("tutor", tutor)
        student_node = ("student", student)

        # Both nodes must exist.
        if (
            tutor_node not in self.graph
            or student_node not in self.graph
        ):
            return False

        # The pair must be a compatibility edge.
        if not self.graph.has_edge(tutor_node, student_node):
            return False

        # The tutor must have a defined capacity.
        if tutor not in self.tutor_capacities:
            return False

        # Prevent duplicate (tutor, student) assignments.
        if (tutor, student) in self.assignments:
            return False

        # A student may be assigned up to their subject demand (default 1).
        student_demand = max(1, int(self.student_demands.get(student, 1)))
        student_load = sum(
            1 for _, assigned_student in self.assignments
            if assigned_student == student
        )
        if student_load >= student_demand:
            return False

        # The tutor must have remaining capacity.
        tutor_load = sum(
            1 for assigned_tutor, _ in self.assignments
            if assigned_tutor == tutor
        )

        return tutor_load < self.tutor_capacities[tutor]

    def assign(self, tutor, student):
        """Record an assignment only if it is valid."""
        if not self.can_assign(tutor, student):
            raise ValueError(
                f"Cannot assign student {student} "
                f"to tutor {tutor}."
            )

        self.assignments.append((tutor, student))
        self.remaining_capacity[tutor] = (
            self.tutor_capacities[tutor]
            - sum(
                1 for assigned_tutor, _ in self.assignments
                if assigned_tutor == tutor
            )
        )

    def get_matches(self):
        return list(self.assignments)

    def get_unmatched_students(self):
        return list(self.unmatched_students)

    def get_remaining_capacity(self):
        remaining = {}

        for tutor, capacity in self.tutor_capacities.items():
            tutor_load = sum(
                1 for assigned_tutor, _ in self.assignments
                if assigned_tutor == tutor
            )
            remaining[tutor] = capacity - tutor_load

        return remaining
