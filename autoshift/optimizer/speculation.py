"""
Speculated staff: a hypothetical person scheduled as if they were employed. No Frappe imports.

A `Staffing Speculation` document says who they would be — roles, FTE, a start and end
date, a company calendar — and which settled rota they would work. The loader reads the
ones a run selects into a :class:`Speculation` each and folds them into the
`DataPackage` exactly where a real employee's figures go, under the speculation's own
name as a placeholder employee id. Nothing downstream of the package special-cases
them: every rule, the diagnostics and `input_hash` see one more bound employee.

What makes them different is decided here, once:

- **Their rota binds them**, the way a binding role binds a real employee — every
  pattern's role is a binding pair, so the ruleset's `role_binding` choice settles how
  hard. Their pattern days reach `forced` the way a real rota day does through
  `rota.materialize.settled_rows`.
- **They are available on pattern days only.** :func:`pattern_days` is their
  `employee_days`, so no ruleset can put them on a day their rota does not name.
- **They are never written anywhere.** A slot of theirs names the speculation instead of
  an Employee (:func:`slot_person` reads either), and a run carrying any cannot commit.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from autoshift.rota.cycle import Rota, Tenure, occurrences


@dataclass(frozen=True)
class HeldRole:
	"""One `Staffing Speculation Role` row — the `Employee Scheduling Role` it stands in for."""

	role: str
	#: blank inherits the role's own max rooms, as on Employee Scheduling Role
	max_rooms: int | None = None
	#: agreed FTE % in the role; None means no agreed split
	role_fte: float | None = None
	mode_override: str | None = None
	suitability: float = 1.0
	value_multiplier: float = 1.0


@dataclass(frozen=True)
class Pattern:
	"""One `Staffing Speculation Pattern` row, joined to its `Shift Schedule`.

	`rota` carries the speculation's name as its employee and the pattern's own role, so
	`cycle.occurrences` expands it exactly as it expands a real `Shift Schedule Assignment`.
	"""

	rota: Rota
	#: `Shift Location.custom_branch` of the pattern's location; None when it has none,
	#: which the loader refuses (a settled day that names no branch cannot be placed).
	branch: str | None


@dataclass(frozen=True)
class Speculation:
	name: str
	company: str
	fte: float
	tenure: Tenure
	roles: tuple[HeldRole, ...]
	patterns: tuple[Pattern, ...]


def pattern_anchor(create_shifts_after: datetime.date | None, start: datetime.date) -> datetime.date:
	"""A pattern's phase anchor: its own, else the day before the speculated start.

	The same field doing the same double duty as on `Shift Schedule Assignment` — nothing
	before it is generated, and the cycle counts from the week after it.
	"""
	return create_shifts_after or start - datetime.timedelta(days=1)


def settled(speculation: Speculation, days: Iterable[datetime.date]) -> list[tuple[Pattern, datetime.date]]:
	"""Every (pattern, day) in `days` the speculation's rota puts them on.

	Clipped to their tenure, the way `materialize.settled_rows` clips a real rota to
	employment. Sorted, so a package built from it is deterministic.
	"""
	in_scope = sorted(day for day in set(days) if speculation.tenure.covers(day))
	if not in_scope:
		return []
	first, last = in_scope[0], in_scope[-1]
	wanted = set(in_scope)
	found: list[tuple[Pattern, datetime.date]] = []
	for pattern in speculation.patterns:
		found.extend((pattern, day) for day in occurrences(pattern.rota, first, last) if day in wanted)
	return sorted(found, key=lambda item: (item[1], item[0].rota.shift_type, item[0].rota.assignment))


def pattern_days(speculation: Speculation, days: Iterable[datetime.date]) -> set[datetime.date]:
	"""The days of `days` the speculation may be scheduled on at all: their rota's."""
	return {day for _pattern, day in settled(speculation, days)}


def binding_roles(speculation: Speculation) -> set[str]:
	"""The roles their patterns are worked in — what makes them a bound employee."""
	return {pattern.rota.scheduling_role for pattern in speculation.patterns if pattern.rota.scheduling_role}


def problems(speculation: Speculation) -> list[str]:
	"""What makes a speculation unusable, as sentences. Empty when it is fine.

	Checked here rather than only on save so a speculation whose roles have since been
	deactivated still fails loudly at solve time instead of being half-applied.
	"""
	held = {row.role for row in speculation.roles}
	found: list[str] = []
	if not speculation.patterns:
		found.append(f"{speculation.name} has no rota pattern, so it would never be scheduled")
	for pattern in speculation.patterns:
		role = pattern.rota.scheduling_role
		if role not in held:
			found.append(
				f"{speculation.name}'s pattern on {pattern.rota.shift_type} is worked in {role}, which it does not hold"
			)
		if not pattern.branch:
			found.append(
				f"{speculation.name}'s pattern on {pattern.rota.shift_type} is at Shift Location "
				f"{pattern.rota.shift_location}, which has no Branch"
			)
	return found


def slot_person(slot: Mapping) -> str:
	"""Who an `Optimizer Run Slot` is about: its Employee, or its Staffing Speculation.

	The one place a reader turns a slot back into the id the run's `DataPackage` keys on.
	Accepts a child document or a plain dict — both answer `.get`.
	"""
	return slot.get("employee") or slot.get("staffing_speculation") or ""
