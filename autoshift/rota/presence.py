# Copyright (c) 2026, CMDBB and contributors
# For license information, please see license.txt

"""Keeping settled schedules inside an employee's employment.

The DB half of `cycle.Tenure` and `edit.cut_off`. Two jobs, and only the second one writes:

- :func:`tenures` reads `Employee.date_of_joining` / `.relieving_date`. The optimizer's
  loader and :func:`materialize.settled_rows` clip through it **on read**, so nobody is
  scheduled outside their employment whether or not their rota says so.
- :func:`cut_off_leavers` brings the rotas themselves into line: each pattern still running
  past its employee's relieving date is ended there, and one that would only start after it
  is deleted. Run when a solve starts (`Optimizer Run.solve`, the horizon scanner's sweep),
  which is a good moment to check that the schedules match who is actually employed. It
  never changes what a solve sees, because the read-side clip already applies: a horizon
  hashes the same before and after.

Submitted `Shift Assignment` records dated after a relieving date are **not** cancelled
here. The loader leaves them out and reports them (`DataPackage.unresolved_assignments`),
and cancelling them is left to HR.
"""

from __future__ import annotations

import frappe

from .cycle import Tenure
from .edit import cut_off

#: Per-row savepoint name, so one refused delete does not lose the rest.
SAVEPOINT = "autoshift_presence_row"


def tenures(employees) -> dict[str, Tenure]:
	"""Each employee's `Tenure`; an employee with neither date set is omitted (open both ends)."""
	employees = sorted(set(employees or ()))
	if not employees:
		return {}
	out: dict[str, Tenure] = {}
	for row in frappe.get_all(
		"Employee",
		filters={"name": ["in", employees]},
		fields=["name", "date_of_joining", "relieving_date"],
	):
		if row.date_of_joining or row.relieving_date:
			out[row.name] = Tenure(
				joined=frappe.utils.getdate(row.date_of_joining) if row.date_of_joining else None,
				relieved=frappe.utils.getdate(row.relieving_date) if row.relieving_date else None,
			)
	return out


def cut_off_leavers() -> dict:
	"""End every Shift Schedule Assignment at its employee's relieving date.

	Idempotent: a pattern already ending on or before the relieving date is left alone, so
	a second call finds nothing to do. A pattern that never covers a day of employment is
	deleted. If something still links to it (a `Rota Day Note`, a staged draft row), it is
	ended at the relieving date instead, which leaves it covering no days at all.

	Returns `{"ended": [...], "deleted": [...], "employees": [...]}`, naming the
	assignments touched and the employees they belong to.
	"""
	from . import editor, materialize

	relieved = {
		row.name: frappe.utils.getdate(row.relieving_date)
		for row in frappe.get_all(
			"Employee",
			filters={"relieving_date": ["is", "set"]},
			fields=["name", "relieving_date"],
		)
	}
	result: dict[str, list[str]] = {"ended": [], "deleted": [], "employees": []}
	if not relieved:
		return result

	rotas = materialize.load_rotas(set(relieved))
	terminations, deletions = cut_off(rotas, relieved)
	employee_of = {rota.assignment: rota.employee for rota in rotas}

	for termination in terminations:
		frappe.db.set_value(
			"Shift Schedule Assignment",
			termination.assignment,
			"custom_create_shifts_until",
			termination.last_day,
		)
		result["ended"].append(termination.assignment)

	orphaned_schedules: set[str] = set()
	for name in deletions:
		schedule = frappe.db.get_value("Shift Schedule Assignment", name, "shift_schedule")
		frappe.db.savepoint(SAVEPOINT)
		try:
			frappe.delete_doc("Shift Schedule Assignment", name, ignore_permissions=True)
		except frappe.LinkExistsError:
			frappe.db.rollback(save_point=SAVEPOINT)
			frappe.db.set_value(
				"Shift Schedule Assignment", name, "custom_create_shifts_until", relieved[employee_of[name]]
			)
			result["ended"].append(name)
			continue
		if schedule:
			orphaned_schedules.add(schedule)
		result["deleted"].append(name)
	editor.drop_orphaned_schedules(orphaned_schedules)

	result["employees"] = sorted({employee_of[name] for name in result["ended"] + result["deleted"]})
	return result
