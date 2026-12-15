// Copyright (c) 2026, CMDBB and contributors
// For license information, please see license.txt

// Pinned row/column highlights for the matrix-style Desk pages (Role Matrix, Synergy
// Matrix, Rota Editor). Click a column header or a row's first cell to pin that row or
// column; click it again to unpin. Pins stay until Escape or the "Remove Highlights"
// button.
//
// Pins are keyed by data, not by position, so they survive a page re-rendering its table
// (a discipline switch, a staged edit): every `<tr>` carries `data-hl-row` and every cell
// of a column, its header included, carries `data-hl-col`. Matching by attribute rather
// than column index is what lets this work under rowspans and grouped headers.
//
// NOTE: no `import` here, deliberately — doctype/page scripts on this app stay plain
// scripts. Loaded via frappe.require() and reached through the namespace below.

frappe.provide("autoshift.pin_highlight");

(function () {
	const STYLE_ID = "autoshift-pin-highlight-styles";
	const TINT = "rgba(36, 144, 239, 0.16)";

	function inject_styles() {
		if (document.getElementById(STYLE_ID)) return;
		// background-image, not background: the pages' own cell colours (bands, zebra
		// stripes, opaque sticky columns) stay underneath and the tint layers over them.
		// `table.as-pinnable` lifts specificity above the pages' `!important` band rules,
		// whose `background` shorthand would otherwise reset the image to none.
		const css = `
			table.as-pinnable tr.as-pin-row > td, table.as-pinnable tr.as-pin-row > th,
			table.as-pinnable td.as-pin-col, table.as-pinnable th.as-pin-col {
				background-image: linear-gradient(${TINT}, ${TINT}) !important;
			}
			table.as-pinnable tr.as-pin-row > td.as-pin-col, table.as-pinnable tr.as-pin-row > th.as-pin-col {
				background-image: linear-gradient(${TINT}, ${TINT}), linear-gradient(${TINT}, ${TINT}) !important;
			}
			table.as-pinnable [data-hl-row-handle], table.as-pinnable th[data-hl-col] { cursor: pointer; }
		`;
		const style = document.createElement("style");
		style.id = STYLE_ID;
		style.textContent = css;
		document.head.appendChild(style);
	}

	const css_escape = (value) =>
		window.CSS && CSS.escape ? CSS.escape(value) : String(value).replace(/["\\]/g, "\\$&");

	let next_id = 0;

	/**
	 * Wire pinning into `$container` (delegated, so the table may be re-rendered freely).
	 *
	 * - Column handles: any `th[data-hl-col]`.
	 * - Row handles: any cell marked `data-hl-row-handle`; its row key is the closest
	 *   `tr[data-hl-row]`. Several rows may share one key (the Rota Editor's AM/PM rows
	 *   under one employee) and pin together.
	 * - Clicks on links, buttons and inputs inside a handle are left alone.
	 *
	 * `page` (optional) gets a "Remove Highlights" inner button, shown only while
	 * something is pinned. `ignore_escape()` (optional) lets a page keep Escape for itself
	 * when it has something of its own open (a context menu, say).
	 *
	 * Call the returned `apply()` after every re-render.
	 */
	autoshift.pin_highlight.attach = function ($container, { page, ignore_escape } = {}) {
		inject_styles();
		const ns = `.as_pin_${++next_id}`;
		const rows = new Set();
		const cols = new Set();
		let $button = null;

		function apply() {
			const $tables = $container.find("table");
			$tables.addClass("as-pinnable");
			$tables.find(".as-pin-row").removeClass("as-pin-row");
			$tables.find(".as-pin-col").removeClass("as-pin-col");
			rows.forEach((key) =>
				$tables.find(`tr[data-hl-row="${css_escape(key)}"]`).addClass("as-pin-row")
			);
			cols.forEach((key) =>
				$tables.find(`[data-hl-col="${css_escape(key)}"]`).addClass("as-pin-col")
			);
			if ($button) $button.toggle(rows.size + cols.size > 0);
		}

		function clear() {
			rows.clear();
			cols.clear();
			apply();
		}

		function toggle(set, key) {
			if (key == null || key === "") return;
			if (set.has(key)) set.delete(key);
			else set.add(key);
			apply();
		}

		if (page) {
			$button = page.add_inner_button(__("Remove Highlights"), () => clear());
			$button.hide();
		}

		$container
			.on(`click${ns}`, "th[data-hl-col]", (e) => {
				if ($(e.target).closest("a, button, input, select, textarea").length) return;
				toggle(cols, $(e.currentTarget).attr("data-hl-col"));
			})
			.on(`click${ns}`, "[data-hl-row-handle]", (e) => {
				if ($(e.target).closest("a, button, input, select, textarea").length) return;
				toggle(rows, $(e.currentTarget).closest("tr").attr("data-hl-row"));
			});

		$(document).on(`keydown${ns}`, (e) => {
			if (e.key !== "Escape" || !(rows.size + cols.size)) return;
			// Only the page on screen; an Escape meant for an input, a dialog or the page's
			// own popup is not ours.
			if (!$container.is(":visible")) return;
			if ($(e.target).is("input, select, textarea, [contenteditable='true']")) return;
			if ($(".modal.show:visible").length) return;
			if (ignore_escape && ignore_escape()) return;
			clear();
		});

		apply();
		return { apply, clear };
	};
})();
