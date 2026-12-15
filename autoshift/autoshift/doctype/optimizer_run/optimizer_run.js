// Copyright (c) 2026, CMDBB and contributors
// For license information, please see license.txt

// NOTE: no `import` here, deliberately — see bulk_employee_settings.js. The rendering
// itself lives in public/js/schedule_view.js (the tab shell) and the panes it loads,
// all shared with Optimizer Studio and pulled in on demand via frappe.require().

function render_schedule_view(frm) {
	const field = frm.fields_dict.schedule_view_html;
	if (!field) return;

	let $wrapper = field.$wrapper.find(".autoshift-schedule-view");
	if (!$wrapper.length) {
		$wrapper = $('<div class="autoshift-schedule-view"></div>').appendTo(field.$wrapper);
	}

	// Rendered in every state, unsaved Drafts included. The Week tab reads the
	// Shift Assignments on the books when the run has nothing of its own to show,
	// and a run that failed to solve is precisely the one whose week needs looking
	// at — which the old solved-runs-only guard made impossible.
	frappe.require("/assets/autoshift/js/schedule_view.js", () => {
		autoshift.schedule_view.render($wrapper, {
			run: frm.is_new() ? null : frm.doc.name,
			status: frm.doc.status,
			week: frm.doc.date || null,
			// `filters` is the chart's own discipline/branch selection — narrowed
			// server-side, because the sections, the coverage headline and the leave
			// list all follow the band set (see `wallchart.api.get_week_chart`).
			week_chart: (week, filters) =>
				frappe
					.call({
						method: "autoshift.wallchart.api.get_week_chart",
						args: {
							week,
							run: frm.is_new() ? null : frm.doc.name,
							mode: frm.doc.mode || "Bounded",
							disciplines: JSON.stringify((filters || {}).disciplines || []),
							branches: JSON.stringify((filters || {}).branches || []),
							weekdays: JSON.stringify((filters || {}).weekdays || []),
							// Left out entirely until the "Highlight" picker has been built at
							// least once — an explicit empty list means highlight nobody, which
							// is not the same thing as never having asked (see
							// `wallchart.api._highlight_selection`).
							...(filters && filters.highlight_roles !== undefined
								? { highlight_roles: JSON.stringify(filters.highlight_roles) }
								: {}),
						},
					})
					.then((r) => r.message),
			statistics: () => frm.call("get_run_statistics").then((r) => r.message),
			schedule: () => frm.call("get_schedule_events").then((r) => r.message),
			solver_log: () => frm.doc.solver_log || "",
		});
	});
}

// Everything a planner has to be told before a solve, in one dialog rather than a stack
// of them: whether this input has already been solved, whether the ruleset is about to
// re-plan somebody whose schedule is not the planner's to set, and whether that person's
// settled week is still the import's unconfirmed reading. A settled week nothing records
// yet needs no mention: the solve reads it straight off the Shift Schedule.
function confirm_and_solve(frm) {
	frappe.require("/assets/autoshift/js/rota.js", () => {
		Promise.all([
			frm.call("check_duplicates"),
			frm.call("check_binding_rule_gap"),
			frm.call("check_unconfirmed_rotas"),
		]).then(([{ message: duplicates }, { message: binding }, { message: unconfirmed }]) => {
			const { n: cache_hits_n, cached_runs_list_link: link } = duplicates;
			let msg =
				cache_hits_n == 0
					? __(
							"Run the optimizer? Large problems that don't finish quickly will automatically continue in the background."
					  )
					: __(
							"Identical run detected: {0} {1} already solved this exact input. Run the optimizer anyway?",
							[cache_hits_n, link]
					  );
			// A settled schedule that no rule enforces is silently overwritten, and
			// nothing downstream would show that — so say it before solving, not after.
			if (binding && binding.gap) {
				msg =
					`<p class="text-warning">${__(
						"{0} employee(s) hold a Scheduling Role whose assignments are binding ({1}), but this ruleset includes neither <b>Bind settled schedules</b> rule. Their settled schedules will be ignored and re-planned from scratch.",
						[binding.employees, frappe.utils.escape_html(binding.roles.join(", "))]
					)}</p>` + `<p>${msg}</p>`;
			}
			msg = autoshift.rota.unconfirmed_note(unconfirmed) + msg;

			frappe.confirm(msg, () => {
				frm.call("solve").then(() => frm.reload_doc());
			});
		});
	});
}

// A solved run's rules are its snapshot; `ruleset` only says which named ruleset holds
// exactly those rules today. Say so when that is not simply the one it was solved from.
function describe_ruleset(frm) {
	const { ruleset, ruleset_snapshot: snapshot, origin_ruleset: origin, status } = frm.doc;
	if (status === "Draft" || !snapshot) return;
	const esc = frappe.utils.escape_html;
	if (!ruleset) {
		frm.dashboard.set_headline_alert(
			__(
				"Headless: no Optimization Ruleset holds the rules this run was solved with any more{0}. They are kept in its Ruleset Snapshot; Duplicate re-runs them.",
				[origin ? __(" ({0} has changed or been deleted since)", [esc(origin)]) : ""]
			),
			"orange"
		);
	} else if (origin && ruleset !== origin) {
		frm.dashboard.set_headline_alert(
			__(
				"Solved from {0}, which no longer holds these rules; {1} holds exactly the same ones.",
				[esc(origin), esc(ruleset)]
			),
			"blue"
		);
	}
}

frappe.ui.form.on("Optimizer Run", {
	refresh(frm) {
		render_schedule_view(frm);
		describe_ruleset(frm);

		if (frm.doc.status === "Failed") {
			frm.disable_save();
		}

		if (frm.doc.status === "Draft") {
			frm.add_custom_button(__("Solve"), () => confirm_and_solve(frm)).addClass(
				"btn-primary"
			);
		}

		if (frm.doc.status === "Solving") {
			// Poll until the (background) job completes
			setTimeout(() => frm.reload_doc(), 5000);
		}

		if (frm.doc.status === "Solved") {
			frm.add_custom_button(__("Approve"), () => {
				frappe.confirm(
					__("Approve this schedule? No changes can be made after approval."),
					() => {
						frm.call("approve").then(() => frm.reload_doc());
					}
				);
			}).addClass("btn-success");
		}

		if (frm.doc.status === "Approved") {
			frm.add_custom_button(__("Commit"), () => {
				frappe.confirm(
					__("Create Shift Assignment records for all slots? This cannot be undone."),
					() => {
						frm.call("commit").then(() => frm.reload_doc());
					}
				);
			}).addClass("btn-danger");
		}

		// Runs are immutable once solving starts: re-trying, restarting, or
		// abandoning a stuck Solving run is done via a duplicate Draft
		if (["Solving", "Solved", "Failed", "Approved", "Committed"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Re-run (New Copy)"), () => {
				frappe.confirm(
					__(
						"Create a new Draft run with the same configuration? This run is left untouched."
					),
					() => {
						frm.call("duplicate").then((r) => {
							frappe.set_route("Form", "Optimizer Run", r.message);
						});
					}
				);
			}).addClass(frm.doc.status === "Failed" ? "btn-primary" : "");
		}
	},
});
