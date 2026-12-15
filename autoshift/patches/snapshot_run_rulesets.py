"""Give runs solved before Optimization Ruleset Snapshot existed a snapshot, where one can
be proven.

Nothing on such a run records the rules it solved with: its `ruleset` names a document
that may have been edited since. The one honest source is its cached `DataPackage`, and
only when that still hashes to the run's own `hash` — then it is, byte for byte, the
input the run solved. A run without one keeps no snapshot and goes on reading its named
ruleset live, exactly as before; inventing a snapshot from today's ruleset would record
a guess as fact.
"""

import frappe

from autoshift.autoshift.doctype.optimization_ruleset_snapshot import (
	optimization_ruleset_snapshot as snapshots,
)
from autoshift.autoshift.doctype.optimizer_run.optimizer_run import datapackage_cache_key
from autoshift.optimizer.types import DataPackage


def execute():
	snapshots.refresh_ruleset_hashes()
	if frappe.cache is None:
		return
	frozen: set[str] = set()
	for run in frappe.get_all(
		"Optimizer Run",
		filters={"status": ["!=", "Draft"], "ruleset_snapshot": ["is", "not set"]},
		fields=["name", "hash", "ruleset"],
	):
		raw = frappe.cache.get_value(datapackage_cache_key(run.name))
		if raw is None or not run.hash:
			continue
		try:
			data = DataPackage.loads(raw)
		except Exception:
			continue
		if data.input_hash() != run.hash:
			continue
		snapshot = snapshots.ensure(data.rules)
		if not snapshot:
			continue
		frappe.db.set_value(
			"Optimizer Run",
			run.name,
			{"ruleset_snapshot": snapshot, "origin_ruleset": run.ruleset},
			update_modified=False,
		)
		frozen.add(snapshot)
	snapshots.relink_runs(frozen)
