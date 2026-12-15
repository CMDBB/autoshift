"""The rules a run was solved with, kept apart from the named ruleset that supplied them.

A named `Optimization Ruleset` is a living document: editing it must not rewrite what an
already-solved run was solved with. So the moment a run's result is persisted
(`solver.run_solve`), the rule specs its `DataPackage` actually carried are frozen here,
in a document named by `types.rules_hash` of those specs. Identical selections share one
snapshot; nothing ever edits one.

Each named ruleset stores the same hash of its current rules (`ruleset_hash`). A solved
run's `ruleset` field is *derived*: whichever named ruleset currently hashes to the run's
snapshot (its `origin_ruleset` first, if that still does), or empty — a "headless" run,
whose rules no named ruleset holds any more. `relink_runs` keeps that derivation current;
everything that can change a ruleset's hash ends in `refresh_ruleset_hashes`.
"""

import frappe
from frappe.model.document import Document

from autoshift.optimizer.types import rules_hash

DOCTYPE = "Optimization Ruleset Snapshot"


class OptimizationRulesetSnapshot(Document):
	def autoname(self):
		self.name = rules_hash(_specs_of_rows(self.rules or []))

	def validate(self):
		if not self.is_new():
			frappe.throw(frappe._("A ruleset snapshot is immutable."))


def _specs_of_rows(rows) -> tuple[tuple[str, str, str, float], ...]:
	return tuple(
		sorted(
			(
				row.rule,
				row.builtin_key or "",
				row.implementation_code or "",
				float(1.0 if row.weight is None else row.weight),
			)
			for row in rows
		)
	)


# ── run side ───────────────────────────────────────────────────────────────────


def ensure(specs) -> str | None:
	"""Name of the snapshot holding exactly `specs`, created if no run has used them yet.

	None for an empty selection: only a test-injected `DataPackage` carries one, and
	"every built-in at weight 1" is not a ruleset anybody can match.
	"""
	if not specs:
		return None
	name = rules_hash(specs)
	if frappe.db.exists(DOCTYPE, name):
		return name
	doc = frappe.new_doc(DOCTYPE)
	for rule, key, code, weight in sorted(specs):
		doc.append("rules", {"rule": rule, "builtin_key": key, "implementation_code": code, "weight": weight})
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		pass  # a concurrent solve froze the same rules first; it's the same document
	return name


def specs_of(snapshot: str) -> tuple[tuple[str, str, str, float], ...]:
	"""The snapshot's specs, in `DataPackage.rules` order (by rule name)."""
	rows = frappe.get_all(
		"Optimization Ruleset Snapshot Rule",
		filters={"parent": snapshot, "parenttype": DOCTYPE},
		fields=["rule", "builtin_key", "implementation_code", "weight"],
	)
	if not rows:
		frappe.throw(frappe._("Optimization Ruleset Snapshot {0} holds no rules.").format(snapshot))
	return _specs_of_rows(rows)


def rule_names_of(snapshot: str) -> list[str]:
	return frappe.get_all(
		"Optimization Ruleset Snapshot Rule",
		filters={"parent": snapshot, "parenttype": DOCTYPE},
		pluck="rule",
	)


def matching_ruleset(snapshot: str | None, origin: str | None = None) -> str | None:
	"""The named ruleset a run solved with `snapshot` shows as its own, or None (headless).

	Its origin when that still matches, so an unchanged ruleset keeps its runs even while
	a copy of it exists; otherwise the first match by name, for determinism.
	"""
	if not snapshot:
		return None
	matches = frappe.get_all(
		"Optimization Ruleset", filters={"ruleset_hash": snapshot}, pluck="name", order_by="name asc"
	)
	if origin in matches:
		return origin
	return matches[0] if matches else None


def relink_runs(snapshots) -> None:
	"""Re-derive `ruleset` on every solved run whose snapshot is among `snapshots`.

	Draft runs are left alone: their `ruleset` is the planner's choice, not a derivation.
	"""
	for snapshot in {s for s in snapshots if s}:
		origins = frappe.get_all(
			"Optimizer Run",
			filters={"ruleset_snapshot": snapshot, "status": ["!=", "Draft"]},
			pluck="origin_ruleset",
			distinct=True,
		)
		for origin in origins:
			frappe.db.set_value(
				"Optimizer Run",
				{
					"ruleset_snapshot": snapshot,
					"status": ["!=", "Draft"],
					"origin_ruleset": origin if origin else ["is", "not set"],
				},
				"ruleset",
				matching_ruleset(snapshot, origin),
				update_modified=False,
			)


# ── named-ruleset side ─────────────────────────────────────────────────────────


def ruleset_specs(rows) -> tuple[tuple[str, str, str, float], ...]:
	"""What `data_loader._load_rules` would resolve these ruleset rows to, unfiltered.

	`rows` carry `rule` and `weight`. An unimplemented rule contributes neither key nor
	code, so a ruleset holding one can never match a snapshot — and could never have
	solved to make one.
	"""
	weight_by_rule = {row.rule: float(1.0 if row.weight is None else row.weight) for row in rows if row.rule}
	if not weight_by_rule:
		return ()
	meta = {
		r.name: r
		for r in frappe.get_all(
			"Optimization Rule",
			filters={"name": ["in", list(weight_by_rule)]},
			fields=["name", "implementation_type", "builtin_key", "implementation_code"],
		)
	}
	specs = []
	for name, weight in weight_by_rule.items():
		rule = meta.get(name)
		key = (rule.builtin_key or "") if rule and rule.implementation_type == "Built-in" else ""
		code = (rule.implementation_code or "") if rule and rule.implementation_type == "Custom Code" else ""
		specs.append((name, key, code, weight))
	return tuple(sorted(specs))


def ruleset_hash(rows) -> str | None:
	specs = ruleset_specs(rows)
	return rules_hash(specs) if specs else None


def refresh_ruleset_hashes(rulesets: list[str] | None = None) -> None:
	"""Recompute `ruleset_hash` of `rulesets` (all of them when None), relinking runs.

	The catch-all for everything that changes a ruleset's rules without saving the
	ruleset itself: editing a rule's code, the built-in sync's database writes, a rule
	deleted out from under a ruleset.
	"""
	if rulesets is None:
		rulesets = frappe.get_all("Optimization Ruleset", pluck="name")
	touched: set[str] = set()
	for name in rulesets:
		rows = frappe.get_all(
			"Optimization Ruleset Rule",
			filters={"parent": name, "parenttype": "Optimization Ruleset"},
			fields=["rule", "weight"],
		)
		new = ruleset_hash(rows)
		old = frappe.db.get_value("Optimization Ruleset", name, "ruleset_hash")
		if new != old:
			frappe.db.set_value("Optimization Ruleset", name, "ruleset_hash", new, update_modified=False)
			touched.update({old, new})
	relink_runs(touched)


def rulesets_using(rule: str) -> list[str]:
	return frappe.get_all(
		"Optimization Ruleset Rule",
		filters={"rule": rule, "parenttype": "Optimization Ruleset"},
		pluck="parent",
		distinct=True,
	)
