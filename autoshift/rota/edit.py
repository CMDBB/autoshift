# Copyright (c) 2026, CMDBB and contributors
# For license information, please see license.txt

"""Staging and applying hand-edits to a bound employee's rota. Pure Python, no Frappe.

Pairs with `autoshift.rota.cycle` (the expansion rule) and `autoshift.rota.materialize`
(the read/create-Shift-Assignment half). This module is the logic behind the Rota Editor
page: given the `Rota` rows `materialize.load_rotas` already reads, and a list of staged
`Change`s, compute what `Shift Schedule Assignment` documents need to exist afterwards —
never touching Frappe itself, so the one invariant that matters (a batch of edits produces
a coherent new set of assignments, not a half-applied mess) is testable without a database.

A hand edit never rewrites a `Rota` in place: the assignment it touches is always replaced
wholesale by a fresh one, created without `custom_unconfirmed` — see `autoshift.rota` for
why (an imported rota is silver standard until a planner has looked at it, and touching a
pattern is looking at it). A `Shift Schedule` an edit no longer needs is only ever deleted
if this app created it (`Shift Schedule.custom_manually_edited`) — a shared,
zawin2frappe-owned schedule is never touched, only unlinked (the one `Shift Schedule
Assignment` row pointing at it for this employee is what changes).

**A superseded pattern is ended, not deleted.** The turning point is the first day of the
view the edit was made in (`view_start`): every source row that was already running before
it is *terminated* there (`EditPlan.terminate` -> `custom_create_shifts_until`), and the
replacement starts the next day. What somebody worked last year therefore stays on the
books, readable and expandable, instead of being replaced by a claim that they always
worked what they work now. Only a row with no life before the turning point is deleted
outright (`EditPlan.delete`): it never generated a day, so a tombstone for it says nothing.

That rule is why `create_shifts_after` is never moved. It carries the pattern's phase as
well as its start (see `_phase_anchor`), so it cannot also absorb "and now it means
something else from here" — moving it either loses the phase or rewrites when the pattern
began. Ending the old row and starting a new one keeps both facts true, and is the same
shape HRMS's own `Holiday List Assignment` uses, minus the end date it gets for free from
being single-valued per employee.

Editing a view that **starts in the past** therefore really does rewrite from that date —
the turning point is wherever the planner is looking, on the principle that what you see is
what you change. `EditPlan.retroactive` says when that is happening so the caller can say
so out loud.

The one edit that replaces nothing is a "promote": it confirms every silver pattern one
employee still has, as they stand, by clearing the flag in place (`EditPlan.promote`).

**Periodicity is derived, not identity.** A group of edits is keyed on what a single
`Shift Schedule Assignment` can say — `(employee, shift_type, branch, scheduling_role,
collateral_roles)`, see :func:`group_key` — and *not* on cadence or anchor, which are
outcomes of folding the changes rather than inputs to the grouping. This is what lets a
genuinely varying multi-week
pattern (several same-cadence assignments at different phases, which is what zawin2frappe
emits) be edited at all: every one of a group's member rows, whatever their own cadence,
is resampled into a per-view-week `phases` map (`_Group.phases`, `phase -> weekdays`) before
any `Change` is folded in, and `minimal_cycle` reads the *smallest* cadence that map still
needs once every change has landed. Editing a single occurrence inside a view wider than
the pattern's current cadence is therefore exactly how a 1-week rota becomes a 2-week one —
no separate "make this a rota" action exists, or is needed: `apply_changes` notices the
phases stopped agreeing and promotes it, `minimal_cycle` recomputing on every fold means it
demotes back to weekly just as readily if a later edit makes the phases agree again. Emitted
as `EditPlan.cadence_changes`, one line per touched pattern whose cadence actually moved —
the Rota Editor renders these in its transcript.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable
from dataclasses import dataclass

from .cycle import FREQUENCY_LABEL, WEEKDAY_LABEL, Rota, first_covered_week, monday_of, occurrences


def weekday_range_label(weekdays: Iterable[int]) -> str:
	"""Compress a weekday set into a compact label: `{1, 2, 4}` -> `"Tue-Wed, Fri"`.

	Used both for the transcript ("moved from AM Tue-Wed to AM Tue-Fri") and to describe
	a pattern the grid is about to show, so a run of consecutive days reads as a range
	rather than a list.
	"""
	days = sorted(set(weekdays))
	if not days:
		return "none"
	short = {i: WEEKDAY_LABEL[i][:3] for i in range(7)}
	runs: list[tuple[int, int]] = []
	start = prev = days[0]
	for day in days[1:]:
		if day == prev + 1:
			prev = day
			continue
		runs.append((start, prev))
		start = prev = day
	runs.append((start, prev))
	return ", ".join(short[a] if a == b else f"{short[a]}-{short[b]}" for a, b in runs)


def _cadence_label(cycle_weeks: int) -> str:
	return FREQUENCY_LABEL.get(cycle_weeks, f"Every {cycle_weeks} Weeks")


@dataclass(frozen=True)
class Change:
	"""One staged edit, at single-occurrence granularity.

	`op` is one of "add", "move", "remove", "retag", "backdate", "promote". A "promote"
	carries only `employee` — see `EditPlan.promote`. A "move", "remove" or "retag"
	identifies the occurrence it touches via `from_assignment` (a `Shift Schedule
	Assignment` docname) + `from_weekday`; an "add" has neither, and needs `company` since
	there is no source `Rota` to take it from. `to_shift_type`/`to_branch` left `None` on a
	"move" mean "unchanged" — most drags only move a weekday within the same pattern, which
	is deliberately the cheap path.

	A **"backdate"** is the one op that touches no occurrence at all: it names a pattern
	whose first week falls *after* the view (so the grid shows nothing of it) and asks for
	it to start at the view instead. `from_weekday` is unused; the pattern is identified
	the same way every other op identifies its source group. It exists because
	`create_shifts_after` is no longer quietly pulled backwards to keep a pattern on
	screen — see `cycle.ANCHOR_LEAD_WEEKS` and the design notes — so a pattern that starts
	later than the window is now genuinely absent from it, and moving it earlier has to be
	something a planner asks for and sees in the transcript.

	A **"retag"** changes which Scheduling Role one occurrence is worked in and nothing
	else: same day, same shift type, same branch, new `scheduling_role`. It is mechanically
	a move between two groups that differ only in their role, which is exactly what it
	means — the half-day stays where it is and the work done in it changes.

	`from_assignment` may be `None` (or a docname nothing in `rotas` matches — e.g. a
	prior change in the same batch already replaced it) when the occurrence being touched
	is itself a not-yet-applied edit — the editor lets a chip stay draggable before Apply,
	see `rota.editor._effective_rotas`. `from_shift_type`/`from_branch`/
	`from_scheduling_role`/`from_collateral_roles` are then how the group is still found:
	caller-supplied identity for the source pattern, used in place of resolving one through
	`from_assignment`. `from_shift_type is not None` is the signal that they were supplied
	at all — any of the others may legitimately be `None`/empty (no branch, no role), so
	none of them can carry that signal itself.

	`from_phase`/`to_phase` say *which* week of the editor's current view the touched
	occurrence lives in (0-indexed from the view's first day) — the whole mechanism
	behind auto-detecting a cadence change, see the module docstring. A view only one
	week wide leaves both at their default 0, which is exactly the pre-multi-week
	behaviour: every occurrence is "the" occurrence.
	"""

	op: str
	employee: str
	company: str | None = None
	#: The Scheduling Role this operation *targets*: the role an "add" creates its pattern
	#: in (there is no source `Rota` to take one from, exactly as with `company`), and the
	#: role a "retag" moves an occurrence into. Ignored by "move" and "remove", which keep
	#: whatever the pattern they touch is already worked in — see `from_scheduling_role`.
	scheduling_role: str | None = None
	to_shift_type: str | None = None
	to_weekday: int | None = None
	to_branch: str | None = None
	to_phase: int = 0
	from_assignment: str | None = None
	from_shift_type: str | None = None
	from_branch: str | None = None
	#: The source pattern's own role and collateral duties — part of its group identity
	#: now that a role splits one `(employee, shift_type, branch)` into several patterns,
	#: and what a chained edit on a still-pending chip resolves the group through.
	from_scheduling_role: str | None = None
	from_collateral_roles: tuple[str, ...] = ()
	from_weekday: int | None = None
	from_phase: int = 0


@dataclass(frozen=True)
class NewAssignment:
	"""A `Shift Schedule Assignment` (+ backing `Shift Schedule`) `apply_changes` says
	must exist afterwards. Always fresh — see the module docstring."""

	employee: str
	company: str
	shift_type: str
	branch: str | None
	weekdays: frozenset[int]
	cycle_weeks: int
	anchor: datetime.date | None
	#: The role the shifts this pattern generates are worked in, and any duties worked on
	#: top of them. Taken from whatever the group replaces, so an edit to *when* somebody
	#: works never quietly changes *what* they work; an "add" gets it from its `Change`.
	scheduling_role: str | None = None
	collateral_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class Termination:
	"""One superseded `Shift Schedule Assignment`, and the last day it stays in force.

	Applied as `custom_create_shifts_until = last_day`; the row is otherwise left exactly
	as it is, so the pattern it describes keeps expanding correctly over every week it
	actually ran.
	"""

	assignment: str
	last_day: datetime.date


@dataclass(frozen=True)
class EditPlan:
	"""What a batch of `Change`s resolves to: assignments to end or delete, and their
	replacements to create. An assignment untouched by any change, and one whose net
	effect is a no-op (e.g. a move immediately undone), appears in none of the lists.

	`terminate` and `delete` split the superseded rows by whether they have a past to
	keep (see the module docstring): a row already running before the turning point is
	ended there, one that had not started yet is removed. Every source row of a changed
	group lands in exactly one of the two.

	`promote` lists silver assignments to confirm in place, i.e. to keep exactly as they are
	but clear `custom_unconfirmed` on. It never names an assignment that is also in
	`terminate` or `delete`: that one is being superseded, and every replacement is gold
	anyway.

	`cadence_changes` and `successions` are informational, and never themselves a reason
	to end, delete or create anything beyond what the lists above already say.
	`cadence_changes` covers a pattern whose *cadence* moved as a side effect of folding
	the batch (a 1-week rota that just picked up a second, differing phase; or one that
	converged back to weekly) — see the module docstring. `successions` states each
	ending in the transcript's own terms, because "this pattern stops on the 4th and
	another starts on the 5th" is a fact about the books that no single staged change
	mentions.

	`retroactive` is set when the turning point is in the past — see the module
	docstring. Purely a flag to warn on; it changes nothing about the plan.
	"""

	delete: tuple[str, ...] = ()
	create: tuple[NewAssignment, ...] = ()
	promote: tuple[str, ...] = ()
	cadence_changes: tuple[str, ...] = ()
	terminate: tuple[Termination, ...] = ()
	successions: tuple[str, ...] = ()
	retroactive: bool = False


def _divisors(n: int) -> list[int]:
	"""Ascending divisors of `n`, `n` itself last — `minimal_cycle` always finds one."""
	return [d for d in range(1, n + 1) if n % d == 0]


def minimal_cycle(phases: dict[int, frozenset[int]], view_weeks: int) -> int:
	"""The smallest cadence a `phase -> weekdays` map over `view_weeks` actually needs:
	the least divisor `d` of `view_weeks` such that phase `p`'s weekdays equal phase
	`p % d`'s, for every `p` in `range(view_weeks)`. `d = view_weeks` always qualifies
	(every phase trivially equals itself), so this never fails to return.
	"""
	empty: frozenset[int] = frozenset()
	for d in _divisors(view_weeks):
		if all(phases.get(p, empty) == phases.get(p % d, empty) for p in range(view_weeks)):
			return d
	return view_weeks  # unreachable — d = view_weeks above always satisfies the check


def _phase_anchor(view_start: datetime.date, phase: int) -> datetime.date:
	"""`create_shifts_after` for a freshly created phase-`phase` row, anchored against the
	editor's current view: the day before that phase's own first week, so
	`cycle.first_covered_week` resolves back to exactly that week — `view_start` is a
	Monday, so this is the Sunday before it, which is also the alignment zawin2frappe's
	own phase anchoring produces (see `cycle`'s module docstring).

	Set for **every** cadence, weekly included, which is the difference succession makes.
	A weekly row used to be created with no anchor at all, because with nothing ever
	being ended there was no harm in a pattern claiming to run since the beginning of
	time; now that it supersedes a predecessor on a specific day, it has to start there
	and not before, or the two overlap across the whole of history.
	"""
	return view_start + datetime.timedelta(weeks=phase) - datetime.timedelta(days=1)


def _runs_before(rota: Rota, day: datetime.date) -> bool:
	"""Was this pattern already in force at some point before `day`?

	The question that decides whether a superseded row is ended or deleted: a row with a
	past is a record of weeks somebody actually worked, a row without one is a plan that
	never happened. Answered from the rota's own start rather than from the books,
	because a pattern that was in force and generated nothing (a week fully covered by
	leave, say) is still a true statement about what was arranged.

	A rota with no handover boundary at all claims every week there has ever been, so it
	always has a past.
	"""
	if not rota.weekdays:
		return False
	if rota.anchor is None:
		return True
	# The earliest day it can reach: the Monday of its first covered week, and never
	# on or before the boundary itself.
	start = max(
		monday_of(rota.anchor) + datetime.timedelta(weeks=1), rota.anchor + datetime.timedelta(days=1)
	)
	return start < day


def cut_off(rotas: Iterable[Rota], relieved: dict[str, datetime.date]) -> tuple[list[Termination], list[str]]:
	"""End every pattern that outlives its employee, at their relieving date.

	The same succession rule a hand edit follows, with the relieving date as the turning
	point: a pattern already in force on or before it is *ended* there
	(`custom_create_shifts_until`), and one that would only have started afterwards is
	*deleted* — it never covers a day the person is employed, so a tombstone for it says
	nothing. A pattern already ending on or before the relieving date is left alone; one
	ending after it is pulled back.

	Returns `(terminations, deletions)`, both sorted by assignment for a stable result.
	"""
	terminations: list[Termination] = []
	deletions: list[str] = []
	for rota in rotas:
		last_day = relieved.get(rota.employee)
		if last_day is None:
			continue
		if rota.until is not None and rota.until <= last_day:
			continue
		if _runs_before(rota, last_day + datetime.timedelta(days=1)):
			terminations.append(Termination(assignment=rota.assignment, last_day=last_day))
		else:
			deletions.append(rota.assignment)
	terminations.sort(key=lambda t: t.assignment)
	deletions.sort()
	return terminations, deletions


def group_key(
	employee: str,
	shift_type: str,
	branch: str | None,
	scheduling_role: str | None,
	collateral_roles: Iterable[str] = (),
) -> tuple:
	"""The identity of one pattern — the unit a single `Shift Schedule Assignment` can
	represent.

	**The role is part of it.** Two half-days at the same shift type and branch worked in
	*different* Scheduling Roles are two patterns, not one, and must end up as two
	documents: `Shift Schedule Assignment.custom_scheduling_role` is single-valued, so
	folding them together would silently re-role one of them. The same goes for the
	collateral duties riding on a pattern. The count of assignments therefore scales with
	(shift type x branch x role x duty set) rather than (shift type x branch) — deliberately
	so; a document per distinguishable pattern is the only shape that can record what is
	actually worked.

	Cadence is still *not* in the key — see the module docstring. That remains an outcome
	of folding, which is what lets a weekly pattern become fortnightly by being edited.
	"""
	return (employee, shift_type, branch, scheduling_role, tuple(sorted(collateral_roles)))


def rota_key(rota: Rota) -> tuple:
	"""`group_key` for a `Rota` as it stands on the books."""
	return group_key(
		rota.employee,
		rota.shift_type,
		rota.shift_location,
		rota.scheduling_role,
		rota.collateral_roles,
	)


class _Group:
	"""One `group_key` pattern being folded, as a per-view-week `phases` map rather than a
	flat weekday set — see the module docstring for why."""

	__slots__ = (
		"branch",
		"collateral_roles",
		"company",
		"employee",
		"original_phases",
		"phases",
		"scheduling_role",
		"shift_type",
		"sources",
	)

	def __init__(self, employee, shift_type, branch, scheduling_role=None, collateral_roles=()):
		self.employee = employee
		self.shift_type = shift_type
		self.branch = branch
		self.scheduling_role: str | None = scheduling_role
		self.collateral_roles: tuple[str, ...] = tuple(collateral_roles)
		self.company: str | None = None
		self.phases: dict[int, set[int]] = {}
		self.original_phases: dict[int, frozenset[int]] = {}
		self.sources: set[str] = set()

	def label(self) -> str:
		"""How the transcript names this pattern: shift type, branch, role."""
		parts = [self.shift_type]
		if self.branch:
			parts.append(f"({self.branch})")
		if self.scheduling_role:
			parts.append(f"as {self.scheduling_role}")
		return " ".join(parts)


def apply_changes(
	rotas: Iterable[Rota],
	changes: Iterable[Change],
	view_start: datetime.date | None = None,
	view_weeks: int = 1,
	today: datetime.date | None = None,
) -> EditPlan:
	"""Fold a batch of `Change`s onto the current `Rota`s, and say what must change in
	the DB to match.

	`view_start`/`view_weeks` are the editor's current view — the window every `Change`'s
	`from_phase`/`to_phase` is relative to, and the span `minimal_cycle` resamples a
	group's actual weekday-per-week content over. `view_start` is also **the turning
	point**: every superseded row runs to the day before it and every replacement starts
	on it (see the module docstring). It may be omitted (any Monday will do) when every
	touched pattern is, and stays, weekly *and* nothing needs ending — a cadence that
	never exceeds one week is invariant to which week you sample it from, but the date a
	succession happens on is not, so a real caller always passes one.

	`today` only decides `EditPlan.retroactive`; omitted, the plan simply never claims to
	be rewriting the past.

	A "group" is the unit a single `Shift Schedule Assignment` can represent — one
	:func:`group_key`, though a cadence wider than one week needs one row per phase.
	Groups are seeded from whatever `Rota`s already share that
	key, resampled into `phases` (`phase index -> weekdays occupied that week`) so a
	pre-existing multi-phase pattern is read back exactly as it already behaves — a
	weekly member contributes to every phase (cycle 1 ignores phase alignment, see
	`cycle.occurrences`), a wider one only to the phase(s) its own anchor actually reaches.
	"""
	if view_start is None:
		view_start = datetime.date(2000, 1, 3)  # an arbitrary Monday; irrelevant unless
		# some touched pattern's cadence exceeds one week, which needs an explicit
		# view_start to resample correctly (see the module and _phase_anchor docstrings).
	rotas = list(rotas)
	by_name = {r.assignment: r for r in rotas}
	by_key: dict[tuple, list[Rota]] = {}
	for r in rotas:
		if r.until is not None and r.until < view_start:
			# Already ended before the turning point: history, and this batch's business
			# starts at `view_start`. Left out of `sources` so no edit can end or delete
			# it a second time. It contributes no occurrences to the view either, so the
			# phase resampling below is unaffected by the omission.
			continue
		by_key.setdefault(rota_key(r), []).append(r)

	def week_bounds(phase: int) -> tuple[datetime.date, datetime.date]:
		start = view_start + datetime.timedelta(weeks=phase)
		return start, start + datetime.timedelta(days=6)

	groups: dict[tuple, _Group] = {}
	promoted: set[str] = set()

	def group_for(key) -> _Group:
		if key not in groups:
			group = _Group(*key)
			members = by_key.get(key, ())
			for r in members:
				group.sources.add(r.assignment)
				group.company = group.company or r.company
			for phase in range(view_weeks):
				start, end = week_bounds(phase)
				group.phases[phase] = {day.weekday() for m in members for day in occurrences(m, start, end)}
			group.original_phases = {p: frozenset(s) for p, s in group.phases.items()}
			groups[key] = group
		return groups[key]

	for change in changes:
		if change.op == "promote":
			promoted.add(change.employee)
			continue
		src_rota = by_name.get(change.from_assignment) if change.from_assignment else None
		# Prefer the caller-supplied source identity — it still resolves when the touched
		# occurrence is itself an unapplied edit with no real Shift Schedule Assignment to
		# look up (see the Change docstring) — falling back to `src_rota` only for callers
		# that never supply it (unit tests constructing Change directly; pre-existing
		# behaviour for a plain from_assignment reference).
		supplied = change.from_shift_type is not None
		src_shift_type = change.from_shift_type if supplied else (src_rota.shift_type if src_rota else None)
		src_branch = change.from_branch if supplied else (src_rota.shift_location if src_rota else None)
		src_role = (
			change.from_scheduling_role if supplied else (src_rota.scheduling_role if src_rota else None)
		)
		src_collateral = (
			change.from_collateral_roles if supplied else (src_rota.collateral_roles if src_rota else ())
		)
		src_company = (
			change.company if change.company is not None else (src_rota.company if src_rota else None)
		)

		if change.op == "backdate":
			if src_shift_type is None:
				continue
			src_key = group_key(change.employee, src_shift_type, src_branch, src_role, src_collateral)
			group = group_for(src_key)
			members = by_key.get(src_key, ())
			starts = [first_covered_week(m, view_start) for m in members if m.weekdays]
			# How far ahead of the view the pattern begins. Taken over the whole group and
			# in whole weeks, so several rows sitting at different phases keep their
			# offsets from each other; a pattern already reaching the view has nothing to
			# ask for.
			delta = min(starts) - view_start if starts else datetime.timedelta()
			if delta <= datetime.timedelta():
				continue
			for phase in range(view_weeks):
				week_start = view_start + delta + datetime.timedelta(weeks=phase)
				group.phases[phase] = {
					day.weekday()
					for m in members
					for day in occurrences(m, week_start, week_start + datetime.timedelta(days=6))
				}
			continue

		if change.op in ("move", "remove", "retag"):
			if src_shift_type is None:
				continue  # already gone from a prior change in this batch, or unknown
			src_key = group_key(change.employee, src_shift_type, src_branch, src_role, src_collateral)
			group_for(src_key).phases[change.from_phase].discard(change.from_weekday)

		if change.op in ("move", "retag"):
			if src_shift_type is None:
				continue
			# A retag leaves the occurrence exactly where it is and changes only the role
			# it is worked in; a move is the other way round. Both are the same operation
			# on the same pair of groups, which is why they share this branch — the role
			# is simply part of the destination key now (see `group_key`).
			retag = change.op == "retag"
			shift_type = src_shift_type if retag else (change.to_shift_type or src_shift_type)
			branch = (
				src_branch if retag else (change.to_branch if change.to_branch is not None else src_branch)
			)
			# A move into another group is not a change of role: dragging a half-day to
			# another branch keeps what is worked during it.
			role = change.scheduling_role if retag else src_role
			weekday = change.from_weekday if retag else change.to_weekday
			phase = change.from_phase if retag else change.to_phase
			dst = group_for(group_key(change.employee, shift_type, branch, role, src_collateral))
			dst.phases[phase].add(weekday)
			dst.company = dst.company or src_company
		elif change.op == "add":
			dst = group_for(
				group_key(change.employee, change.to_shift_type, change.to_branch, change.scheduling_role)
			)
			dst.phases[change.to_phase].add(change.to_weekday)
			dst.company = dst.company or change.company

	deletes: list[str] = []
	terminations: list[Termination] = []
	creates: list[NewAssignment] = []
	cadence_changes: list[str] = []
	successions: list[str] = []
	last_day = view_start - datetime.timedelta(days=1)

	for group in groups.values():
		final_phases = {p: frozenset(s) for p, s in group.phases.items()}
		if final_phases == group.original_phases:
			continue  # net no-op — e.g. a move immediately undone

		ended: list[str] = []
		for name in sorted(group.sources):
			source = by_name.get(name)
			if source is not None and _runs_before(source, view_start):
				terminations.append(Termination(assignment=name, last_day=last_day))
				ended.append(name)
			else:
				# Never ran a day before the turning point, and everything from the
				# turning point on is what this plan is replacing: nothing to preserve.
				deletes.append(name)

		had_content = any(group.original_phases.values())
		has_content = any(final_phases.values())
		new_cycle = minimal_cycle(final_phases, view_weeks) if has_content else None

		if has_content:
			if not group.company:
				raise ValueError(
					f"no company known for {group.employee}/{group.shift_type}: "
					"an add's Change must carry one"
				)
			for phase in range(new_cycle):
				weekdays = final_phases[phase]
				if not weekdays:
					continue
				creates.append(
					NewAssignment(
						employee=group.employee,
						company=group.company,
						shift_type=group.shift_type,
						branch=group.branch,
						weekdays=weekdays,
						cycle_weeks=new_cycle,
						anchor=_phase_anchor(view_start, phase),
						scheduling_role=group.scheduling_role,
						collateral_roles=group.collateral_roles,
					)
				)

		if ended:
			successions.append(
				f"{group.employee}: {group.label()} ends {last_day.isoformat()}"
				+ (f", replaced from {view_start.isoformat()}" if has_content else " and is not replaced")
			)

		if had_content and has_content:
			old_cycle = minimal_cycle(group.original_phases, view_weeks)
			if old_cycle != new_cycle:
				cadence_changes.append(
					f"{group.employee}: {group.label()} periodicity changed from "
					f"{_cadence_label(old_cycle)} to {_cadence_label(new_cycle)}"
				)

	replaced = set(deletes) | {t.assignment for t in terminations}
	promote = sorted(
		r.assignment
		for r in rotas
		if r.unconfirmed and r.employee in promoted and r.assignment not in replaced
	)

	return EditPlan(
		delete=tuple(sorted(deletes)),
		create=tuple(creates),
		promote=tuple(promote),
		cadence_changes=tuple(cadence_changes),
		terminate=tuple(sorted(terminations, key=lambda t: t.assignment)),
		successions=tuple(successions),
		retroactive=today is not None and view_start < today,
	)


def _phase_suffix(phase: int, view_weeks: int) -> str:
	return f" (week {phase + 1})" if view_weeks > 1 else ""


def describe_change(change: Change, rotas: Iterable[Rota], view_weeks: int = 1) -> str:
	"""One transcript line for a staged change, in terms of the pattern it touches
	rather than the single day — "moved from AM Tue-Wed to AM Tue-Fri" reads a lot more
	like what happened than "moved Wed to Fri" does. `view_weeks > 1` additionally names
	the touched week ("Friday (week 2)") wherever a bare weekday is mentioned, since a
	weekday alone stops identifying one occurrence once more than one week is in view.

	Takes the `Rota`s as they stood *before* this change (the caller folds changes in one
	at a time when building a transcript, so each line is frozen against the state it was
	actually staged against, not recomputed later against a batch that has since moved on).
	"""
	by_name = {r.assignment: r for r in rotas}
	weekday = WEEKDAY_LABEL.get(change.to_weekday) if change.to_weekday is not None else None
	from_weekday = WEEKDAY_LABEL.get(change.from_weekday) if change.from_weekday is not None else None
	to_suffix = _phase_suffix(change.to_phase, view_weeks)
	from_suffix = _phase_suffix(change.from_phase, view_weeks)

	if change.op == "promote":
		silver = [r for r in by_name.values() if r.employee == change.employee and r.unconfirmed]
		return f"{change.employee}: confirmed {len(silver)} unconfirmed pattern(s) as they stand"

	if change.op == "retag":
		src = by_name.get(change.from_assignment)
		shift_type = src.shift_type if src else (change.from_shift_type or "?")
		was = (src.scheduling_role if src else change.from_scheduling_role) or "no role"
		now = change.scheduling_role or "no role"
		return f"{change.employee}: {shift_type} {from_weekday}{from_suffix} now worked as {now} (was {was})"

	if change.op == "backdate":
		src = by_name.get(change.from_assignment)
		shift_type = (src.shift_type if src else change.from_shift_type) or "?"
		branch = f" at {src.shift_location}" if src and src.shift_location else ""
		starts = src.anchor + datetime.timedelta(days=1) if src and src.anchor else None
		when = f" (was starting {starts.isoformat()})" if starts else ""
		return f"{change.employee}: started {shift_type}{branch} from this week{when}"

	if change.op == "remove":
		src = by_name.get(change.from_assignment)
		shift_type = src.shift_type if src else "?"
		branch = f" at {src.shift_location}" if src and src.shift_location else ""
		return f"{change.employee}: removed {shift_type} {from_weekday}{from_suffix}{branch}"

	if change.op == "add":
		branch = f" at {change.to_branch}" if change.to_branch else ""
		return f"{change.employee}: added {change.to_shift_type} {weekday}{to_suffix}{branch}"

	# move
	src = by_name.get(change.from_assignment)
	if src is None:
		return f"{change.employee}: moved {from_weekday}{from_suffix} to {change.to_shift_type} {weekday}{to_suffix}"
	same_pattern = (change.to_shift_type or src.shift_type) == src.shift_type and (
		change.to_branch if change.to_branch is not None else src.shift_location
	) == src.shift_location
	before = weekday_range_label(src.weekdays)
	if same_pattern and change.from_phase == change.to_phase:
		after = weekday_range_label((src.weekdays - {change.from_weekday}) | {change.to_weekday})
		branch = f" ({src.shift_location})" if src.shift_location else ""
		week = _phase_suffix(change.to_phase, view_weeks)
		return f"{change.employee}: moved {src.shift_type}{branch}{week} from {before} to {after}"
	from_branch = f" ({src.shift_location})" if src.shift_location else ""
	to_branch = f" ({change.to_branch})" if change.to_branch else ""
	return (
		f"{change.employee}: moved {from_weekday}{from_suffix} from {src.shift_type}{from_branch} "
		f"to {change.to_shift_type}{to_branch} {weekday}{to_suffix}"
	)


def rota_view_weeks(cycle_weeks: int, view_weeks: int) -> bool:
	"""Can a rota of this cadence be drawn, undistorted, in a view this wide?

	True exactly when the view tiles evenly over the cadence: a weekly rota repeats to
	fill a wider view (shown identically in every week of it), and a rota wider than the
	view cannot be represented at all in a narrower one — only one phase of it would be
	visible, which is not its actual pattern and would misreport as a half-empty week.
	Such an employee is filtered out of that view rather than shown wrong — see
	`phase_fractions` for what it is shown instead.
	"""
	return cycle_weeks > 0 and view_weeks % cycle_weeks == 0


def phase_fractions(
	rotas: Iterable[Rota],
	shift_type: str,
	weekdays: Iterable[int],
	view_start: datetime.date,
	cycle_weeks: int,
) -> dict[int, tuple[int, str | None]]:
	"""What a period-incompatible employee's row shows instead of one misleading
	single-phase snapshot: for each of `weekdays`, how many of `shift_type`'s own
	`cycle_weeks` actually put them on that weekday, averaged over one full cycle rather
	than read off whichever phase the current view happens to land on (see
	`rota_view_weeks`) — the fraction is invariant to which `cycle_weeks`-long span of
	weeks you sample, since it is one full cycle either way.

	Returns `{weekday: (occupied, branch)}`, `occupied` in `[0, cycle_weeks]`; `branch`
	is the one location every occupied week agrees on, or `None` if none occupy it or
	they disagree. `occupied == cycle_weeks` is not fractional at all — a weekday that
	simple deserves a real chip, which the caller decides, not this function.
	"""
	members = [r for r in rotas if r.shift_type == shift_type]
	weeks = [
		(view_start + datetime.timedelta(weeks=i), view_start + datetime.timedelta(weeks=i, days=6))
		for i in range(max(cycle_weeks, 1))
	]
	result: dict[int, tuple[int, str | None]] = {}
	for weekday in weekdays:
		occupied = 0
		branches: set[str | None] = set()
		for start, end in weeks:
			hit_branches = {
				m.shift_location
				for m in members
				for day in occurrences(m, start, end)
				if day.weekday() == weekday
			}
			if hit_branches:
				occupied += 1
				branches |= hit_branches
		result[weekday] = (occupied, next(iter(branches)) if len(branches) == 1 else None)
	return result
