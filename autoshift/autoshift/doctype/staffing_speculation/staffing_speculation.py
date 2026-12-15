# Copyright (c) 2026, CMDBB and contributors
# For license information, please see license.txt

"""A hypothetical person, scheduled as if employed. See `autoshift.optimizer.speculation`.

This module is the DB half: it turns documents into `speculation.Speculation`s, for the
loader (`optimizer.data_loader`) and for its own validation, so a speculation is checked
by the same reading on save as at solve time.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from autoshift.optimizer import speculation
from autoshift.rota.cycle import FREQUENCY_WEEKS, WEEKDAY_INDEX, Rota, Tenure


class StaffingSpeculation(Document):
	def validate(self):
		if self.to_date and getdate(self.to_date) < getdate(self.from_date):
			frappe.throw(_("End Date cannot be before Start Date."))
		held = [row.scheduling_role for row in self.roles or []]
		duplicates = sorted({role for role in held if held.count(role) > 1})
		if duplicates:
			frappe.throw(_("Each Scheduling Role may be listed once: {0}").format(", ".join(duplicates)))
		if frappe.db.exists("Employee", self.speculation_name):
			frappe.throw(
				_(
					"{0} is the id of a real Employee. A speculation is scheduled under its own "
					"name, so pick one no Employee has."
				).format(self.speculation_name)
			)
		found = speculation.problems(_read(self))
		if found:
			frappe.throw("<br>".join(found), title=_("This speculation cannot be scheduled"))


def load(names: list[str]) -> list[speculation.Speculation]:
	"""The named speculations, read for a solve. Sorted by name, for a deterministic package."""
	return [_read(frappe.get_doc("Staffing Speculation", name)) for name in sorted(set(names))]


def selected(doc) -> list[str]:
	"""The speculation names an Optimizer Run or Horizon Scan selects."""
	return sorted({row.staffing_speculation for row in doc.get("staffing_speculations") or []})


def _read(doc) -> speculation.Speculation:
	schedules = {
		row.shift_schedule: frappe.get_cached_doc("Shift Schedule", row.shift_schedule)
		for row in doc.patterns or []
		if row.shift_schedule
	}
	locations = {row.shift_location for row in doc.patterns or [] if row.shift_location}
	branches = (
		dict(
			frappe.get_all(
				"Shift Location",
				filters={"name": ["in", list(locations)]},
				fields=["name", "custom_branch"],
				as_list=True,
			)
		)
		if locations
		else {}
	)
	start = getdate(doc.from_date)
	end = getdate(doc.to_date) if doc.to_date else None

	patterns = []
	for row in doc.patterns or []:
		schedule = schedules.get(row.shift_schedule)
		if schedule is None:
			continue
		until = getdate(row.create_shifts_until) if row.create_shifts_until else None
		if end is not None:
			until = min(until, end) if until else end
		rota = Rota(
			# Unique per row and recognisably not a Shift Schedule Assignment docname:
			# carried into error messages, never looked up.
			assignment=f"{doc.name}#{row.idx}",
			employee=doc.name,
			company=doc.company,
			shift_type=schedule.shift_type,
			shift_location=row.shift_location,
			weekdays=frozenset(WEEKDAY_INDEX[day.day] for day in schedule.repeat_on_days or []),
			cycle_weeks=FREQUENCY_WEEKS.get(schedule.frequency, 1),
			anchor=speculation.pattern_anchor(
				getdate(row.create_shifts_after) if row.create_shifts_after else None, start
			),
			until=until,
			scheduling_role=row.scheduling_role,
		)
		patterns.append(speculation.Pattern(rota=rota, branch=branches.get(row.shift_location)))

	return speculation.Speculation(
		name=doc.name,
		company=doc.company,
		fte=float(doc.fte if doc.fte is not None else 100.0),
		tenure=Tenure(joined=start, relieved=end),
		roles=tuple(
			speculation.HeldRole(
				role=row.scheduling_role,
				max_rooms=int(row.max_rooms) if row.max_rooms else None,
				role_fte=float(row.role_fte) if row.role_fte else None,
				mode_override=row.assignment_mode_override or None,
				suitability=float(row.suitability) if row.suitability else 1.0,
				value_multiplier=float(row.value_multiplier) if row.value_multiplier else 1.0,
			)
			for row in doc.roles or []
		),
		patterns=tuple(patterns),
	)
