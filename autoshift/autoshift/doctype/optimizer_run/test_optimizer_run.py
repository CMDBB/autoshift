# Copyright (c) 2026, CMDBB and Contributors
# See license.txt

import datetime
import json
from typing import Any

import frappe
from frappe.tests import IntegrationTestCase

from autoshift.autoshift.doctype.optimizer_run.optimizer_run import (
	OptimizerRun,
	datapackage_cache_key,
)
from autoshift.optimizer import data_loader
from autoshift.optimizer.types import DataPackage, planning_days

# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
# These tests inject a synthetic DataPackage into the cache and never touch real
# HR records (they *rely* on Alice/Bob not existing — see the ignore_links
# flag set). Pruning these links from the recursive test-record walk matters: the
# Leave Application subtree alone drags in the whole hrms/erpnext graph, whose
# generation only ever worked on sites with warmed-up state (e.g. frappe's own
# "Test ToDo" workflow tries to email a wkhtmltopdf print of every new ToDo and
# dies on a pristine, unserved site).
IGNORE_TEST_RECORD_DEPENDENCIES = [
	"Leave Application",
	"Employee",
	"Shift Type",
	"Shift Location",
	"Branch",
	"Scheduling Role",
	"Employee Scheduling Role",
]

MONDAY = datetime.date(year=2026, month=6, day=22)


def pkg(**overrides) -> DataPackage:
	"""
	Minimal valid DataPackage: 1 salaried employee, 1 AM shift, 1 day, 1 branch.
	Override any field to build specific scenarios.
	"""
	base: dict[str, Any] = {
		"flags": set(),
		"employees": ["Alice", "Bob"],
		"shift_types": ["Day", "Night"],
		"working_days": [MONDAY + datetime.timedelta(days=i) for i in range(7)],
		"branches": ["Branch1"],
		"roles": ["ER Nurse"],
		"role_discipline": {"ER Nurse": "ER"},
		"employee_roles": {"Alice": ("ER Nurse",), "Bob": ("ER Nurse",)},
		"target_shifts": {"Alice": 5, "Bob": 5},
		"role_target_shifts": {},
		"max_rpe": {("Alice", "ER Nurse"): 1, ("Bob", "ER Nurse"): 1},
		"rooms": {("ER", "Branch1"): 2},
		"disciplines": ["ER"],
		"leave_blocked": set(),
		"forced": set(),
		"shift_preferences": {
			"Alice": {"Day": 1.0, "Night": 0.5},
			"Bob": {"Day": 0.5, "Night": 1.0},
		},
	}
	base.update(overrides)
	if "employee_roles" not in overrides:
		base["employee_roles"] = {e: ("ER Nurse",) for e in base["employees"]}
		base["max_rpe"] = {(e, "ER Nurse"): 1 for e in base["employees"]}
	if "shift_preferences" not in overrides and ("shift_types" in overrides or "employees" in overrides):
		n_shifts: int = len(base["shift_types"])
		base["shift_preferences"] = {
			e: {s: 1 / n_shifts for s in base["shift_types"]} for e in base["employees"]
		}
	return DataPackage(**base)


class IntegrationTestOptimizerRun(IntegrationTestCase):
	"""
	Integration tests for OptimizerRun.
	Use this class for testing interactions between multiple components.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.cache = frappe.cache

	def setUp(self):
		super().setUp()
		self.test_record: OptimizerRun = self.globalTestRecords["Optimizer Run"][0]
		self.test_record = frappe.get_doc(self.test_record)
		self.test_record.insert()

	def tearDown(self):
		super().tearDown()
		frappe.delete_doc("Optimizer Run", self.test_record.name, force=True)

	def test_pkg_injection(self):
		"""
		Smoke test on:
		- The cache mechanism
		- The solve() method (on a basic data package)

		`ignore_links` is set on `self.test_record`, not on whatever document
		`run_solve` itself fetches and saves — see `solver.run_solve`'s own `ignore_links`
		parameter, which is what actually reaches that save. Pinned with an explicit
		status assertion because this solve silently did nothing at all for a long time
		(an unrelated caching bug returned data that made the model fail to build, and
		neither this test nor `test_no_overfilling_of_shifts` asserted the run had
		actually solved) — a smoke test that never checks for smoke is not one.
		"""
		self.cache.set_value(datapackage_cache_key(self.test_record.name), pkg().dumps())  # ty:ignore[unresolved-attribute]
		self.test_record.flags.ignore_links = True
		self.test_record.solve()
		self.assertEqual(self.test_record.status, "Solved")
		self.assertTrue(self.test_record.get("solution_table"))

	def test_no_overfilling_of_shifts(self):
		"""One room, three nurses each wanting 5 shifts a week: the week holds only
		7 days x 2 shift types x 1 room = 14 room-slots, so the solver may not place
		more than that even though 3 x 5 = 15 is asked for.

		Deliberately checked against `solution_table` / `coverage_table` — the records
		`run_solve` itself just wrote — rather than `get_schedule_events()`: that method
		also renders Shift Type colour metadata for the UI, which needs a real "Shift
		Type" record this test (like the employees) intentionally never creates.
		"""
		self.cache.set_value(  # ty:ignore[unresolved-attribute]
			datapackage_cache_key(self.test_record.name),
			pkg(
				employees=["Alice", "Bob", "Caoimhe"],
				target_shifts={"Alice": 5, "Bob": 5, "Caoimhe": 5},
				rooms={("ER", "Branch1"): 1},
			).dumps(),
		)
		self.test_record.flags.ignore_links = True
		self.test_record.solve()
		self.assertEqual(self.test_record.status, "Solved")
		self.assertLessEqual(len(self.test_record.get("solution_table")), 14)
		for coverage in self.test_record.get("coverage_table"):
			self.assertLessEqual(coverage.staffed_rooms, coverage.capacity)

	# --- utilities tests ---

	def test_objective_breakdown_reads_both_stored_shapes(self):
		"""The statistics panel is fed the drill-down tree, and a run solved before that
		tree existed (a flat `{rule: value}` map) still reads back as rule rows rather
		than as nothing. Employee labels are docnames in the engine, names in the panel."""
		from autoshift.autoshift.doctype.optimizer_run.optimizer_run import _objective_breakdown

		names = {"HR-EMP-1": "Alice"}
		legacy = _objective_breakdown(json.dumps({"Objective: A": -2.0, "Objective: B": 5.0}), names)
		self.assertEqual([n["rule"] for n in legacy], ["Objective: B", "Objective: A"])
		self.assertTrue(all("children" not in n for n in legacy))

		tree = _objective_breakdown(
			json.dumps(
				{
					"version": 2,
					"rules": [
						{
							"rule": "Objective: A",
							"value": 3.0,
							"levels": ["Employee", "Day"],
							"children": [
								{
									"label": "HR-EMP-1",
									"value": 3.0,
									"children": [{"label": "2026-06-22", "value": 3.0}],
								}
							],
						}
					],
				}
			),
			names,
		)
		employee = tree[0]["children"][0]
		self.assertEqual(employee["label"], "Alice")
		# only the Employee level is relabelled; a day that happens to share an id is not
		self.assertEqual(employee["children"][0]["label"], "2026-06-22")

		self.assertIsNone(_objective_breakdown("", names))
		self.assertIsNone(_objective_breakdown("not json", names))

	def test_fulltime_shifts_counts_weekdays_only(self):
		"""One shift per weekday, none at the weekend — the attainable maximum, since
		`one_shift_per_day` caps an employee at a single shift a day.

		Pinned because this was a true divide (`weekday() / 5`) until 2026-08-26, which
		ramped the weight down across the week and totalled 3.0 for a Mon-Fri week
		instead of 5, capping everyone at ~60% of their real availability.
		"""
		from autoshift.optimizer.data_loader import _fulltime_shifts_in_period

		week = [MONDAY + datetime.timedelta(days=i) for i in range(7)]
		self.assertEqual(_fulltime_shifts_in_period(week[:5]), 5)  # Mon-Fri
		self.assertEqual(_fulltime_shifts_in_period(week), 5)  # weekend adds nothing
		self.assertEqual(_fulltime_shifts_in_period(week[5:]), 0)  # Sat+Sun only
		self.assertEqual(_fulltime_shifts_in_period(week * 2), 10)  # scales with horizon

	def test_standard_ruleset_outbids_assignment_cost_for_rooms(self):
		"""The Standard Ruleset's room-utilization weight must beat what the shift-preference
		objective charges to open one room.

		`room_coverage` takes the minimum over a discipline's roles, so a room costs at least
		two assignments; at equal weights the solver mostly declines to schedule anyone.
		"""
		from autoshift.optimizer.rules import BUILTIN_RULES

		weights = {
			row.rule: row.weight
			for row in frappe.get_all(
				"Optimization Ruleset Rule",
				filters={"parent": "Standard Ruleset", "parenttype": "Optimization Ruleset"},
				fields=["rule", "weight"],
			)
		}
		names = {
			row.builtin_key: row.name
			for row in frappe.get_all(
				"Optimization Rule",
				filters={"implementation_type": "Built-in"},
				fields=["name", "builtin_key"],
			)
		}
		rooms = weights.get(names.get("room_utilization_objective"))
		preferences = weights.get(names.get("suitability_preference_objective"))
		self.assertIsNotNone(rooms, "Standard Ruleset has no room-utilization row")
		self.assertEqual(rooms, BUILTIN_RULES["room_utilization_objective"].default_weight)
		if preferences is not None:
			self.assertGreater(rooms, 2 * preferences)

	def test_unbounded_exceeds_any_bounded_integrated(self):
		modes = frappe.get_meta("Optimizer Run").get_field("mode").options.split("\n")
		bounded_max = max(
			len(d)  # ty:ignore[invalid-argument-type]
			for d in (planning_days(MONDAY, m) for m in modes)
			if hasattr(d, "__len__")  # => is bounded
		)

		for i, _ in enumerate(planning_days(MONDAY, "Unbounded")):
			if i > bounded_max:
				break
		else:
			self.fail(f"Unbounded planning_days is bounded by {bounded_max}")

	def test_ruleset_snapshot_follows_named_rulesets(self):
		"""A solved run keeps the rules it solved with, and shows whichever named ruleset
		holds exactly those — its origin first, another identical one once the origin
		changes, none (headless) once none does."""
		from autoshift.autoshift.doctype.optimization_ruleset_snapshot import (
			optimization_ruleset_snapshot as snapshots,
		)

		standard = frappe.get_doc("Optimization Ruleset", "Standard Ruleset")
		# weighted unlike the Standard Ruleset, which would otherwise match the run too
		rows = [{"rule": row.rule, "weight": (row.weight or 1.0) + 0.5} for row in standard.rules]

		def ruleset(name):
			frappe.delete_doc("Optimization Ruleset", name, force=True, ignore_missing=True)
			doc = frappe.get_doc({"doctype": "Optimization Ruleset", "ruleset_name": name, "rules": rows})
			return doc.insert(ignore_permissions=True)

		origin = ruleset("_Test Snapshot Origin")
		specs = snapshots.ruleset_specs(origin.rules)
		self.test_record.db_set("ruleset", origin.name)
		self.cache.set_value(datapackage_cache_key(self.test_record.name), pkg(rules=specs).dumps())  # ty:ignore[unresolved-attribute]
		self.test_record.flags.ignore_links = True
		self.test_record.solve()
		self.test_record.reload()

		self.assertEqual(self.test_record.status, "Solved")
		self.assertEqual(self.test_record.ruleset_snapshot, origin.ruleset_hash)
		self.assertEqual(self.test_record.origin_ruleset, origin.name)
		self.assertEqual(self.test_record.ruleset, origin.name)
		self.assertEqual(snapshots.specs_of(self.test_record.ruleset_snapshot), specs)

		twin = ruleset("_Test Snapshot Twin")
		origin.rules[0].weight = (origin.rules[0].weight or 1.0) + 1
		origin.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Optimizer Run", self.test_record.name, "ruleset"), twin.name)

		frappe.delete_doc("Optimization Ruleset", twin.name)
		self.test_record.reload()
		self.assertFalse(self.test_record.ruleset)
		# what a solved run reads back is still what it solved with
		self.assertEqual(data_loader._load_rules(self.test_record), specs)

		copy = frappe.get_doc("Optimizer Run", self.test_record.duplicate())
		self.assertEqual(copy.ruleset_snapshot, self.test_record.ruleset_snapshot)
		self.assertEqual(data_loader._load_rules(copy), specs)

		frappe.delete_doc("Optimizer Run", copy.name, force=True)
		frappe.delete_doc("Optimization Ruleset", origin.name, force=True)
