import colorsys
import heapq
import itertools
import json

import frappe
from frappe.model.document import Document

from autoshift.optimizer import data_loader, rules, types
from autoshift.optimizer.speculation import slot_person
from autoshift.utils import background_workers_alive as _background_workers_alive

# Time given to the synchronous attempt before falling back to a background job.
SYNC_TIME_LIMIT = 5


def datapackage_cache_key(run_name) -> str:
	# v3: packages cached before role binding existed carry no binding_pairs /
	# binding_conflicts, so a stale entry would silently unfreeze a settled schedule
	# v4: adds unresolved_assignments, and the Shift Assignments a run sees can now change
	# under it (autoshift.rota materialises settled schedules just before a solve)
	# v5: employees are clipped to their employment (date_of_joining..relieving_date), so a
	# stale entry would still schedule a leaver after they leave
	return f"DataPackage:v5:{run_name}"


# Approximate hue (HSV degrees) of each named "Roster Color" on Shift Type, so a
# Shift Type that already has one anchors the auto-generated palette around it.
_NAMED_COLOR_HUE = {
	"red": 0,
	"orange": 25,
	"yellow": 48,
	"lime": 85,
	"green": 142,
	"cyan": 190,
	"blue": 217,
	"violet": 258,
	"fuchsia": 292,
	"pink": 330,
}


def _fmt_time(value) -> str:
	"""Format a Shift Type time (``datetime.timedelta``/string) as ``HH:MM``."""
	if not value:
		return ""
	parts = str(value).split(":")
	if len(parts) < 2:
		return str(value)
	return f"{int(parts[0]):02d}:{parts[1]}"


def _hsv_hex(hue: float, sat: float, val: float) -> str:
	r, g, b = colorsys.hsv_to_rgb((hue % 360) / 360.0, sat, val)
	return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


def _hue_to_pair(hue: float) -> tuple[str, str]:
	"""(background, border) hex for a hue"""
	return _hsv_hex(hue, 0.7, 0.7), _hsv_hex(hue, 0.9, 0.9)


def _assign_shift_colors(shift_type_names, shift_meta) -> dict[str, tuple[str, str]]:
	"""Map each Shift Type to a (background, border) hex pair."""
	fixed: dict[str, float] = {}
	for st in sorted(shift_type_names):
		meta = shift_meta.get(st)
		named = (meta.color or "").strip().lower() if meta else ""
		if named in _NAMED_COLOR_HUE:
			fixed[st] = _NAMED_COLOR_HUE[named]
		else:
			raise ValueError(f"No color found for shift {meta}")

	return {st: _hue_to_pair(hue) for st, hue in fixed.items()}


class OptimizerRun(Document):
	def before_save(self):
		if not self.status:
			self.status = "Draft"
		if not self.type:
			self.type = "Manual"
		if self.status == "Draft" and not self.ruleset and not self.ruleset_snapshot:  # ty:ignore[unresolved-attribute]
			frappe.throw(frappe._("Choose the Optimization Ruleset this run should solve with."))

	def on_update(self):
		# A Draft's inputs (ruleset, leave and staff speculations) are still editable, and a
		# package cached before the edit — the form's duplicate check loads one — would
		# otherwise be what Solve reads.
		if self.status == "Draft" and frappe.cache is not None:
			frappe.cache.delete_value(datapackage_cache_key(self.name))

	def cache_datapackage(self):
		"""Load this run's `DataPackage`, cached in Redis under its own document name.

		**Deliberately not `@frappe.utils.caching.redis_cache()`** — that decorator keys its
		(1-hour) cache entry on `hash((self,))`, and `Document` carries no `__hash__`/`__eq__`
		override, so Python falls back to identity (`id(self)`). A single-run caller only
		ever calls this once per process and never notices, but anything that creates and
		discards many `Optimizer Run` objects in one long-lived process — the horizon
		scanner's sweep, one per window — hits CPython reusing a just-freed object's address
		for the next one: the next window's run gets the *same* `id()`, the *same* outer
		cache key, and silently gets served back the *previous* window's cached
		`DataPackage` without this body ever running. That produced real corruption: a run
		dated for one week, solved and saved under a completely different week's data,
		input hash and all (caught 2026-10-28; see git history for the run pair that proved
		it). The cache below, keyed on `self.name`, is the correct one — unique per actual
		document, no risk of colliding with an unrelated run — and was always sufficient on
		its own; the outer decorator added nothing but the collision.
		"""
		cache = frappe.cache
		if cache is None:
			return data_loader.load(self)

		dataS = cache.get_value(datapackage_cache_key(self.name))
		if dataS is not None:
			return types.DataPackage.loads(dataS)
		data = data_loader.load(self)
		cache.set_value(datapackage_cache_key(self.name), data.dumps())

		return data

	@frappe.whitelist()
	def check_duplicates(self):
		"""Checks whether another run already solved this exact input.

		Returns the underlying duplicates
		"""
		from autoshift.optimizer.solver import find_cached_runs

		data = self.cache_datapackage()

		cached_names = find_cached_runs(data.input_hash(), exclude_name=self.name)

		return {
			"n": len(cached_names),
			"cached_runs_list_link": frappe.utils.get_filtered_list_link("Optimizer Run", cached_names),
		}

	@frappe.whitelist()
	def check_binding_rule_gap(self):
		"""Does this run's ruleset omit the binding rule while the site marks roles binding?

		Cheap config query — no DataPackage, so it is safe to call before solving.
		"""
		if self.ruleset:  # ty:ignore[unresolved-attribute]
			return data_loader.ruleset_binding_rule_gap(self.ruleset)  # ty:ignore[unresolved-attribute]
		return data_loader.snapshot_binding_rule_gap(self.ruleset_snapshot)  # ty:ignore[unresolved-attribute]

	def planning_window(self):
		"""(first day, last day) of this run's horizon.

		Truncated at 100 days exactly as ``data_loader.load`` truncates it, so an
		``Unbounded`` run reports the span it will actually solve.
		"""
		days = list(itertools.islice(types.planning_days(frappe.utils.getdate(self.date), self.mode), 100))
		return days[0], days[-1]

	@frappe.whitelist()
	def check_unconfirmed_rotas(self):
		"""Imported, unconfirmed rotas this horizon binds people to, per discipline.

		A warning, not a blocker: binding freezes those people to the import's reading of
		the old agenda, which is evidence rather than their contract. Cheap config query —
		safe to call before solving.
		"""
		from autoshift.rota import editor

		first, last = self.planning_window()
		return editor.unconfirmed_rotas(first, last)

	@frappe.whitelist()
	def solve(self):
		"""Solve the run.

		Attempts to solve synchronously within SYNC_TIME_LIMIT seconds.
		If CBC doesn't conclude within that window, the same data is re-queued as a
		background job with the full timeout.

		`self.flags.ignore_links` carries through to the actual `run.save()` inside
		`run_solve` — it fetches its own document, so setting the flag here on `self`
		would otherwise be a no-op. Only a test injecting a synthetic `DataPackage` of
		fictional employees (see `test_optimizer_run.py`) ever sets it; a real solve
		must never bypass this, so the default stays `False`.
		"""
		if self.status != "Draft":
			frappe.throw(frappe._("Only Draft runs can be solved."))
		from autoshift.optimizer.solver import run_solve

		_cut_off_leavers()
		data = self.cache_datapackage()
		self.set("status", "Solving")
		timed_out = run_solve(
			str(self.name), data, time_limit=SYNC_TIME_LIMIT, ignore_links=self.flags.ignore_links
		)
		if timed_out:
			if not _background_workers_alive():
				# Without this guard the run would sit in "Solving" forever with the job
				# rotting in an unserved queue — a dev bench running only `bench serve`
				# has no workers, and nothing else surfaces that.
				frappe.throw(
					frappe._(
						"This problem needs more than {0}s and would continue as a background "
						"job, but no background worker is running to pick it up. Start one "
						"(e.g. <code>bench worker</code>, or run the bench via "
						"<code>bench start</code>) and solve again."
					).format(SYNC_TIME_LIMIT)
				)
			self.reload()
			frappe.enqueue(
				"autoshift.optimizer.solver.run_solve",
				run_name=self.name,
				data=data,
				time_limit=3600,
				ignore_links=self.flags.ignore_links,
				queue="long",
				timeout=3600,
			)
			return "Solving"

		self.reload()
		return self.status

	@frappe.whitelist()
	def duplicate(self):
		"""Create a new Draft run with the same configuration as this one.

		Runs are immutable once solving starts. To re-try a Failed run,
		create a duplicate, the original stays untouched as a record.
		"""
		new_run = frappe.new_doc("Optimizer Run")
		new_run.set("mode", self.mode)  # ty:ignore[unresolved-attribute]
		new_run.set("date", self.date)  # ty:ignore[unresolved-attribute]
		# An attached run's ruleset still holds its exact rules, so the copy follows it like
		# any Draft. A headless one's rules exist only in its snapshot: re-run those.
		new_run.set("ruleset", self.ruleset)  # ty:ignore[unresolved-attribute]
		if not self.ruleset:  # ty:ignore[unresolved-attribute]
			new_run.set("ruleset_snapshot", self.ruleset_snapshot)  # ty:ignore[unresolved-attribute]
			new_run.set("origin_ruleset", self.origin_ruleset)  # ty:ignore[unresolved-attribute]
		new_run.set("type", "Copy")
		for row in self.get("leaves_speculations") or []:
			new_run.append("leaves_speculations", {"leave_application": row.leave_application})
		for row in self.get("staffing_speculations") or []:
			new_run.append("staffing_speculations", {"staffing_speculation": row.staffing_speculation})
		new_run.insert()
		if not self.ruleset:  # ty:ignore[unresolved-attribute]
			# insert() fills an empty field with its default, the Standard Ruleset, which
			# would quietly replace the snapshot this copy exists to re-run
			new_run.db_set("ruleset", None, update_modified=False)
		return new_run.name

	@frappe.whitelist()
	def get_schedule_events(self):
		"""Return the solved schedule plus context as a roster-style grid payload (read-only).

		Three event *kinds*, each rendered in a distinct colour by the form, so the
		proposed schedule can be eyeballed against what already exists:

		  - ``"assigned"``: a slot from THIS run's solution (coloured by Shift Type)
		  - ``"existing"``: a committed ``Shift Assignment`` already on the books
		  - ``"leave"``: an approved (or this run's speculated) ``Leave Application``

		Scope (employees + window) comes from the run's ``DataPackage`` so the
		overlay matches exactly what the optimizer considered. Nothing here touches
		hrms or creates any ``Shift Assignment`` records.

		    {
		      "days": ["YYYY-MM-DD", ...],
		      "employees": [{"name", "employee_name", "roles", "image"}, ...],
		      "events": {employee: {"YYYY-MM-DD": [{"kind", ...}, ...]}},
		    }
		"""
		import datetime

		getdate = data_loader.getdate

		data = self.cache_datapackage()
		in_scope = list(data.employees)

		days = [d.isoformat() for d in types.planning_days(self.date, self.mode)]  # ty:ignore[unresolved-attribute]
		day_set = set(days)
		window_start, window_end = days[0], days[-1]

		events: dict[str, dict[str, list[dict]]] = {}

		def _add(employee, day, payload):
			events.setdefault(employee, {}).setdefault(day, []).append(payload)

		# ── Proposed assignments (this run's solution) ──────────────────────────
		slots = self.get("solution_table") or []
		shift_type_names = {s.shift_type for s in slots}

		# ── Existing committed Shift Assignments overlapping the window ──────────
		# overlap = start_date <= window_end AND (end_date >= window_start OR open-ended)
		existing = (
			frappe.get_all(
				"Shift Assignment",
				filters={"employee": ["in", in_scope], "docstatus": 1, "start_date": ["<=", window_end]},
				or_filters=[["end_date", ">=", window_start], ["end_date", "is", "not set"]],
				fields=["employee", "shift_type", "shift_location", "start_date", "end_date"],
			)
			if in_scope
			else []
		)
		shift_type_names |= {sa.shift_type for sa in existing}

		# Shift Type colour/time metadata, shared by proposed and existing chips
		shift_meta = {
			st.name: st
			for st in (
				frappe.get_all(
					"Shift Type",
					filters={"name": ["in", list(shift_type_names)]},
					fields=["name", "color", "start_time", "end_time"],
				)
				if shift_type_names
				else []
			)
		}

		# Distinct colour per Shift Type for the proposed chips.
		shift_colors = _assign_shift_colors(shift_type_names, shift_meta)

		# Branch source of truth: Shift Assignment -> Shift Location.custom_branch
		loc_names = list({sa.shift_location for sa in existing if sa.shift_location})
		loc_branch = {
			row.name: row.custom_branch
			for row in (
				frappe.get_all(
					"Shift Location",
					filters={"name": ["in", loc_names]},
					fields=["name", "custom_branch"],
				)
				if loc_names
				else []
			)
		}

		for s in slots:
			meta = shift_meta.get(s.shift_type)
			bg, border = shift_colors.get(s.shift_type, ("#eff6ff", "#93c5fd"))
			day = s.date.isoformat() if hasattr(s.date, "isoformat") else str(s.date)
			_add(
				slot_person(s),
				day,
				{
					"kind": "assigned",
					"shift_type": s.shift_type,
					"bg": bg,
					"border": border,
					"start_time": _fmt_time(meta.start_time) if meta else "",
					"end_time": _fmt_time(meta.end_time) if meta else "",
					"branch": s.branch,
					"shift_location": s.shift_location,
					"scheduling_role": s.scheduling_role,
					# a duty worked on top of the shift beside it, not a second shift
					"collateral": bool(s.get("collateral")),
					"forced": bool(s.forced),
				},
			)

		for sa in existing:
			meta = shift_meta.get(sa.shift_type)
			branch = loc_branch.get(sa.shift_location)
			day = getdate(sa.start_date)
			end = getdate(sa.end_date) if sa.end_date else getdate(window_end)
			while day <= end:
				iso = day.isoformat()
				if iso in day_set:
					_add(
						sa.employee,
						iso,
						{
							"kind": "existing",
							"shift_type": sa.shift_type,
							"start_time": _fmt_time(meta.start_time) if meta else "",
							"end_time": _fmt_time(meta.end_time) if meta else "",
							"branch": branch,
							"shift_location": sa.shift_location,
						},
					)
				day += datetime.timedelta(days=1)

		# ── Leaves: approved in-window + this run's speculated pending leaves ────
		speculated = {r.leave_application for r in (self.get("leaves_speculations") or [])}
		leave_rows = (
			frappe.get_all(
				"Leave Application",
				filters={
					"employee": ["in", in_scope],
					"status": "Approved",
					"from_date": ["<=", window_end],
					"to_date": [">=", window_start],
				},
				fields=["name", "employee", "leave_type", "from_date", "to_date"],
			)
			if in_scope
			else []
		)
		if speculated:
			leave_rows += frappe.get_all(
				"Leave Application",
				filters={"name": ["in", list(speculated)]},
				fields=["name", "employee", "leave_type", "from_date", "to_date"],
			)

		seen_leaves: set[str] = set()
		for lv in leave_rows:
			if lv.name in seen_leaves:
				continue
			seen_leaves.add(lv.name)
			day = getdate(lv.from_date)
			end = getdate(lv.to_date)
			while day <= end:
				iso = day.isoformat()
				if iso in day_set:
					_add(
						lv.employee,
						iso,
						{"kind": "leave", "leave_type": lv.leave_type, "speculative": lv.name in speculated},
					)
				day += datetime.timedelta(days=1)

		# Rows: in-scope employees that actually have something to show
		active = [e for e in in_scope if e in events]
		employees = (
			frappe.get_all(
				"Employee",
				filters={"name": ["in", active]},
				fields=["name", "employee_name", "image"],
				order_by="employee_name asc",
			)
			if active
			else []
		)
		# Roles, not designation: designation is payroll data the optimizer no longer reads,
		# and the roles are what explain why somebody appears in a given discipline at all.
		# Speculated staff have no Employee record: drawn after everybody real, by name.
		employees.extend(
			frappe._dict(name=e, employee_name=frappe._("{0} (speculative)").format(e), image=None)
			for e in sorted(set(active) & data.speculative)
		)
		for emp in employees:
			emp["roles"] = list(data.employee_roles.get(emp["name"], ()))

		return {"days": days, "employees": employees, "events": events}

	@frappe.whitelist()
	def get_run_statistics(self):
		"""Aggregate statistics of a solved run: how full the schedule actually is, and why.

		Returns None unless the run carries a solution. Shape:

		    {
		      "totals": {room_slots_staffed, room_slots_capacity, assignments,
		                 assignments_forced, assignments_bound, target_shifts,
		                 employees_considered, employees_scheduled, objective_value},
		      "coverage": [{discipline, staffed, capacity, supply_bound, limiting_role,
		                    branches: [{branch, staffed, capacity}]}],
		      "matrix": [{discipline, branch, date, shift_type, staffed, capacity}],
		      "employees": [{employee, employee_name, target, assigned}],  # by deficit
		      "binding_conflicts": [{employee, scheduling_role, shift_type, date, branch}],
		      "unresolved_assignments": [{employee, date, reason}],
		      "warnings": [{severity, message}],
		      "objective_breakdown": [{rule, value, levels, trimmed, children}] | None,
		    }

		Coverage comes from the persisted ``coverage_table`` (the solver's actual
		``active_rooms`` values); runs solved before that table existed fall back to
		deriving the same numbers from the assignment slots. ``supply_bound`` is the
		scarcest Scheduling Role's total room-slot supply over the horizon (holders'
		FTE ceilings x their max-rooms figures) — the reason a discipline cannot fill
		its configured capacity is almost always that this number is the smaller one.
		"""
		if self.status not in ("Solved", "Approved", "Committed"):
			return None

		data = self.cache_datapackage()
		slots = self.get("solution_table") or []

		coverage_rows = self.get("coverage_table") or []
		if coverage_rows:
			matrix = [
				{
					"discipline": row.discipline,
					"branch": row.branch,
					"date": str(row.date),
					"shift_type": row.shift_type,
					"staffed": int(row.staffed_rooms or 0),
					"capacity": int(row.capacity or 0),
				}
				for row in coverage_rows
			]
		else:
			matrix = _derive_coverage_matrix(data, slots)

		# ── per-discipline coverage summary ─────────────────────────────────────
		by_disc: dict[str, dict] = {}
		for cell in matrix:
			disc = by_disc.setdefault(
				cell["discipline"],
				{"discipline": cell["discipline"], "staffed": 0, "capacity": 0, "branches": {}},
			)
			disc["staffed"] += cell["staffed"]
			disc["capacity"] += cell["capacity"]
			branch = disc["branches"].setdefault(
				cell["branch"], {"branch": cell["branch"], "staffed": 0, "capacity": 0}
			)
			branch["staffed"] += cell["staffed"]
			branch["capacity"] += cell["capacity"]

		supply_bounds = _role_supply_bounds(data)
		coverage = []
		for disc in sorted(by_disc.values(), key=lambda d: d["discipline"]):
			bound = supply_bounds.get(disc["discipline"])
			coverage.append(
				{
					**disc,
					"branches": sorted(disc["branches"].values(), key=lambda b: b["branch"]),
					"supply_bound": bound["supply"] if bound else None,
					"limiting_role": bound["role"] if bound else None,
				}
			)

		# ── employees: assigned vs. FTE target ──────────────────────────────────
		# Counted in *presences* — distinct (employee, date, shift type) — not in rows. An
		# FTE target is a number of half-days, and a collateral duty rides on the half-day
		# its host already occupies, so counting rows would put a lead over their contract
		# for work that costs them no extra time. `rules.fte_ceiling` counts the same way.
		presences = {(slot_person(s), str(s.date), s.shift_type) for s in slots}
		assigned_per_emp: dict[str, int] = {}
		for employee, _day, _shift_type in presences:
			assigned_per_emp[employee] = assigned_per_emp.get(employee, 0) + 1
		employee_names = (
			{
				row.name: row.employee_name
				for row in frappe.get_all(
					"Employee",
					filters={"name": ["in", list(data.employees)]},
					fields=["name", "employee_name"],
				)
			}
			if data.employees
			else {}
		)
		employee_names.update({e: frappe._("{0} (speculative)").format(e) for e in data.speculative})
		employee_rows = sorted(
			(
				{
					"employee": e,
					"employee_name": employee_names.get(e, e),
					"target": data.target_shifts.get(e, 0),
					"assigned": assigned_per_emp.get(e, 0),
				}
				for e in data.employees
			),
			key=lambda r: r["assigned"] - r["target"],
		)

		# ── warnings ────────────────────────────────────────────────────────────
		warnings = []
		with_settings = (
			set(
				frappe.get_all(
					"Employee Settings", filters={"employee": ["in", list(data.employees)]}, pluck="employee"
				)
			)
			if data.employees
			else set()
		)
		# a speculated person has nobody to hold Employee Settings for: uniform is the answer
		missing_settings = len(data.employees) - len(with_settings) - len(data.speculative)
		if missing_settings:
			warnings.append(
				{
					"severity": "warning",
					"message": frappe._(
						"{0} of {1} scheduled employees have no Employee Settings — their shift and "
						"branch preferences fall back to uniform."
					).format(missing_settings, len(data.employees)),
				}
			)
		for disc in coverage:
			if disc["supply_bound"] is not None and disc["supply_bound"] < disc["capacity"]:
				warnings.append(
					{
						"severity": "warning",
						"message": frappe._(
							"{0}: configured capacity is {1} room-slots over this horizon, but role "
							"{2} can supply at most {3} — coverage cannot exceed that, whatever the "
							"ruleset."
						).format(
							disc["discipline"], disc["capacity"], disc["limiting_role"], disc["supply_bound"]
						),
					}
				)
		if data.binding_conflicts:
			sample = ", ".join(
				f"{employee} ({date})"
				for employee, _role, _shift, date, _branch in data.binding_conflicts[:3]
			)
			warnings.append(
				{
					"severity": "warning",
					"message": frappe._(
						"{0} existing Shift Assignment(s) fall on a day the employee is on leave and "
						"were dropped — leave wins over a settled schedule. Fix the underlying "
						"records if that is not what should happen: {1}{2}"
					).format(
						len(data.binding_conflicts),
						sample,
						"…" if len(data.binding_conflicts) > 3 else "",
					),
				}
			)
		if data.unresolved_assignments:
			sample = ", ".join(
				f"{employee} ({date})" for employee, date, _reason in data.unresolved_assignments[:3]
			)
			warnings.append(
				{
					"severity": "warning",
					"message": frappe._(
						"{0} existing Shift Assignment(s) could not be placed and were ignored — "
						"their Shift Location names no branch or discipline, or the employee holds "
						"no Scheduling Role there: {1}{2}"
					).format(
						len(data.unresolved_assignments),
						sample,
						"…" if len(data.unresolved_assignments) > 3 else "",
					),
				}
			)
		under_target = sum(1 for r in employee_rows if r["assigned"] < r["target"])
		if under_target:
			warnings.append(
				{
					"severity": "info",
					"message": frappe._(
						"{0} employee(s) end below their FTE target — once the scarcest role in a "
						"discipline is exhausted, additional assignments open no rooms and are not made."
					).format(under_target),
				}
			)

		breakdown = _objective_breakdown(self.get("objective_breakdown"), employee_names)

		return {
			"totals": {
				"room_slots_staffed": sum(c["staffed"] for c in matrix),
				"room_slots_capacity": sum(c["capacity"] for c in matrix),
				"assignments": len(slots),
				"assignments_collateral": sum(1 for s in slots if s.get("collateral")),
				"presences": len(presences),
				"assignments_forced": sum(1 for s in slots if s.forced),
				# binding is personal now: every row of a bound employee is bound, whichever
				# role the optimizer settled the half-day into
				"assignments_bound": sum(1 for s in slots if slot_person(s) in data.bound_employees()),
				"target_shifts": sum(data.target_shifts.get(e, 0) for e in data.employees),
				"employees_considered": len(data.employees),
				"employees_scheduled": len(assigned_per_emp),
				"objective_value": self.objective_value,  # ty:ignore[unresolved-attribute]
			},
			"coverage": coverage,
			"matrix": matrix,
			"employees": employee_rows,
			"binding_conflicts": [
				{
					"employee": employee,
					"scheduling_role": role,
					"shift_type": shift_type,
					"date": str(date),
					"branch": branch,
				}
				for employee, role, shift_type, date, branch in data.binding_conflicts
			],
			"unresolved_assignments": [
				{"employee": employee, "date": str(date), "reason": reason}
				for employee, date, reason in data.unresolved_assignments
			],
			"warnings": warnings,
			"objective_breakdown": breakdown,
		}

	@frappe.whitelist()
	def approve(self):
		if self.status != "Solved":
			frappe.throw(frappe._("Only Solved runs can be approved."))
		self.db_set("status", "Approved")

	@frappe.whitelist()
	def commit(self):
		if self.status != "Approved":
			frappe.throw(frappe._("Only Approved runs can be committed."))
		from autoshift.optimizer.committer import commit

		commit(str(self.name))


def _cut_off_leavers() -> None:
	"""End leavers' rotas at their relieving date before a solve, and say so if any changed.

	Housekeeping, not input: the loader already clips everyone to their employment on
	read (see `rota.presence`), so this changes nothing the solve sees or hashes. It runs
	here because starting a solve is a natural moment to bring the settled schedules into
	line with who is actually employed.
	"""
	from autoshift.rota.presence import cut_off_leavers

	changed = cut_off_leavers()
	if changed["employees"]:
		frappe.msgprint(
			frappe._(
				"Ended {0} and deleted {1} Shift Schedule Assignment(s) running past the relieving "
				"date of: {2}"
			).format(len(changed["ended"]), len(changed["deleted"]), ", ".join(changed["employees"])),
			title=frappe._("Rotas cut off at relieving date"),
			indicator="blue",
		)


def _objective_breakdown(raw: str | None, employee_names: dict[str, str]) -> list[dict] | None:
	"""The run's persisted objective breakdown as the drill-down tree the panel renders.

	Runs solved before the tree existed carry a flat ``{rule: value}`` map (breakdown
	version 1); they read back as rule nodes with no children, since a solved run is
	immutable and there is nothing left to re-derive the detail from.

	Employee levels are relabelled here rather than in the engine: `optimizer/rules.py`
	is Frappe-free and only ever sees docnames.
	"""
	if not raw:
		return None
	try:
		payload = json.loads(raw)
	except ValueError:
		return None
	if isinstance(payload, dict) and isinstance(payload.get("rules"), list):
		nodes = payload["rules"]
	elif isinstance(payload, dict):  # version 1: the flat per-rule map
		nodes = [
			{"rule": rule, "value": value}
			for rule, value in sorted(payload.items(), key=lambda kv: -abs(kv[1] or 0))
		]
	else:
		return None
	for node in nodes:
		_relabel(node.get("children") or [], node.get("levels") or [], {rules.LEVEL_EMPLOYEE: employee_names})
	return nodes


def _relabel(nodes: list[dict], levels: list[str], by_level: dict[str, dict[str, str]]) -> None:
	"""Swap docname labels for human names, in place, wherever a level has a map.

	A node carries no level of its own — the rule it sits under names one per depth —
	so this walks the levels alongside the tree.
	"""
	labels = by_level.get(levels[0]) if levels else None
	for node in nodes:
		if labels:
			node["label"] = labels.get(node["label"], node["label"])
		_relabel(node.get("children") or [], levels[1:], by_level)


def _derive_coverage_matrix(data, slots) -> list[dict]:
	"""Reconstruct the room-coverage matrix from assignment slots.

	Fallback for runs solved before the solver persisted ``coverage_table``: rebuilds
	what ``active_rooms`` must have been under the ``room_coverage`` rule — per slot,
	the minimum over the discipline's roles of the room-slots their assignees
	contribute, capped at the branch's configured capacity. Exact for solutions where
	that rule was selected with the room-utilization objective (the solver never
	leaves a coverable room unclaimed); an upper bound otherwise.
	"""
	# Gating roles only, exactly as `room_coverage` counts them: a role no room waits on
	# neither opens one nor holds one shut, and taking the minimum over it would report a
	# discipline as unstaffed whenever nobody is working the lead duty.
	roles_per_disc: dict[str, set[str]] = {}
	for role, disc in data.role_discipline.items():
		if data.gates_rooms(role):
			roles_per_disc.setdefault(disc, set()).add(role)

	staffed_by_role: dict[tuple, int] = {}
	for s in slots:
		disc = data.role_discipline.get(s.scheduling_role)
		if not disc or not data.gates_rooms(s.scheduling_role):
			continue
		key = (disc, s.scheduling_role, str(s.date), s.shift_type, s.branch)
		staffed_by_role[key] = staffed_by_role.get(key, 0) + data.max_rpe.get(
			(slot_person(s), s.scheduling_role), 1
		)

	matrix = []
	for disc in data.disciplines:
		roles = roles_per_disc.get(disc, set())
		for branch in data.branches:
			capacity = data.rooms.get((disc, branch), 0)
			if not capacity:
				continue
			for day in data.working_days:
				for shift_type in data.shift_types:
					staffed = min(
						(staffed_by_role.get((disc, r, str(day), shift_type, branch), 0) for r in roles),
						default=0,
					)
					matrix.append(
						{
							"discipline": disc,
							"branch": branch,
							"date": str(day),
							"shift_type": shift_type,
							"staffed": min(staffed, capacity),
							"capacity": capacity,
						}
					)
	return matrix


def _role_supply_bounds(data) -> dict[str, dict]:
	"""Per discipline: the scarcest role's total room-slot supply over the horizon.

	A discipline's coverage is the minimum over the roles that *gate* it (`gates_rooms`), and
	each holder can work at
	most their FTE ceiling (each shift contributing their max-rooms figure), so the
	scarcest role's supply bounds what any ruleset can staff. Optimistic where an
	employee holds several roles (counted fully in each) — presented as "at most",
	never as a promise. A ruleset picking ``fte_soft_ceiling`` over ``fte_ceiling``
	can exceed the figure outright, since the courtesy version only prices going over;
	the marker is then indicative rather than a bound, which the "at most" wording
	already allows for.
	"""
	tol = 0.05  # keep in sync with rules.fte_ceiling
	bounds: dict[str, dict] = {}
	for disc in data.disciplines:
		role_supplies: dict[str, int] = {}
		for role, role_disc in data.role_discipline.items():
			if role_disc != disc or not data.gates_rooms(role):
				continue  # a role no room waits on cannot be the scarce one
			supply = 0
			for e in data.employees:
				if role in data.employee_roles.get(e, ()):
					ceiling = int((1 + tol) * data.target_shifts.get(e, 0))
					supply += data.max_rpe.get((e, role), 1) * ceiling
			role_supplies[role] = supply
		if role_supplies:
			limiting = min(role_supplies, key=lambda r: role_supplies[r])
			bounds[disc] = {"role": limiting, "supply": role_supplies[limiting], "roles": role_supplies}
	return bounds
