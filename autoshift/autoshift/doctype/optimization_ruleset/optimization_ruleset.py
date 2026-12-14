import frappe
from frappe.model.document import Document

from autoshift.autoshift.doctype.optimization_ruleset_snapshot import (
	optimization_ruleset_snapshot as snapshots,
)


class OptimizationRuleset(Document):
	def validate(self):
		self._validate_no_duplicate_rules()
		self._validate_builtin_rule_compatibility()
		self._warn_about_unimplemented_rules()
		self._warn_about_objective_composition()
		self.ruleset_hash = snapshots.ruleset_hash(self.rules or [])

	def on_update(self):
		"""Solved runs show whichever named ruleset holds their exact rules: re-derive that
		for the runs this save made match, or stop matching."""
		before = self.get_doc_before_save()
		old = before.ruleset_hash if before else None
		if old != self.ruleset_hash:
			snapshots.relink_runs({old, self.ruleset_hash})

	def on_trash(self):
		"""A solved run only *shows* this ruleset — its rules are its snapshot's — so let them
		go headless (or to another match) instead of blocking the delete. Draft runs still
		block it: they have nothing else to solve with."""
		if self.ruleset_hash:
			frappe.db.set_value(self.doctype, self.name, "ruleset_hash", None, update_modified=False)
			snapshots.relink_runs({self.ruleset_hash})

	def _validate_builtin_rule_compatibility(self):
		"""Catch bad built-in rule combinations (mutually-exclusive choice groups like Honor +
		Weigh existing assignments, missing `requires`) at save time rather than leaving them
		to surface as a solve-time error. Custom Code rules carry none of this metadata and are
		silently skipped, same as apply_rules does.
		"""
		from autoshift.optimizer.rules import BuiltinRule

		rule_names = [row.rule for row in (self.rules or []) if row.rule]
		if not rule_names:
			return
		builtin_keys = {
			r.builtin_key
			for r in frappe.get_all(
				"Optimization Rule",
				filters={"name": ["in", rule_names], "implementation_type": "Built-in"},
				fields=["builtin_key"],
			)
			if r.builtin_key
		}
		try:
			BuiltinRule.check_ruleset(builtin_keys)
		except ValueError as exc:
			frappe.throw(str(exc))

	def _validate_no_duplicate_rules(self):
		seen = set()
		for row in self.rules or []:
			if row.rule in seen:
				frappe.throw(frappe._("Rule {0} appears more than once.").format(frappe.bold(row.rule)))
			seen.add(row.rule)

	def _warn_about_unimplemented_rules(self):
		"""Unimplemented rules may be drafted into a ruleset, but block solving."""
		rule_names = [row.rule for row in (self.rules or []) if row.rule]
		if not rule_names:
			return
		unimplemented = [
			rule.name
			for rule in frappe.get_all(
				"Optimization Rule",
				filters={"name": ["in", rule_names], "implemented": 0},
				fields=["name"],
			)
		]
		if unimplemented:
			frappe.msgprint(
				frappe._(
					"The following rules are not implemented yet; an Optimizer Run using this "
					"ruleset will refuse to solve until they are: {0}"
				).format(", ".join(frappe.bold(name) for name in unimplemented)),
				indicator="orange",
			)

	def _warn_about_objective_composition(self):
		"""Objective terms come from rules too: warn on likely mistakes, but allow saving."""
		rule_names = [row.rule for row in (self.rules or []) if row.rule]
		if not rule_names:
			return
		kind_by_rule = {
			rule.name: rule.rule_kind
			for rule in frappe.get_all(
				"Optimization Rule",
				filters={"name": ["in", rule_names]},
				fields=["name", "rule_kind"],
			)
		}

		if not any(kind_by_rule.get(name) in ("Objective", "Mixed") for name in rule_names):
			frappe.msgprint(
				frappe._(
					"This ruleset contains no objective rule: the solver has nothing to maximize "
					"and will return an arbitrary feasible schedule (typically nobody assigned). "
					"Fine for pure feasibility checks; otherwise add an Objective rule."
				),
				indicator="orange",
			)

		weighted_constraints = [
			row.rule
			for row in (self.rules or [])
			if row.rule
			and kind_by_rule.get(row.rule) == "Constraint"
			and row.weight is not None
			and float(row.weight) != 1.0
		]
		if weighted_constraints:
			frappe.msgprint(
				frappe._("Weight has no effect on constraint rules: {0}").format(
					", ".join(frappe.bold(name) for name in weighted_constraints)
				),
				indicator="orange",
			)
