# Copyright (c) 2026, CMDBB and contributors
# For license information, please see license.txt

"""Expansion tests for a Shift Schedule's cycle.

Pure Python, no Frappe and no site, the same bargain `test_optimizer.py` and
`test_wallchart.py` make. `rota/cycle.py` re-implements HRMS's own
`create_shifts` because that one collapses any cycle longer than a week (see
`autoshift.rota`), so the thing worth pinning here is the phase: a fortnightly
schedule must fire on alternate weeks and keep firing on the *same* alternate
weeks however far out you ask. Neutral placeholders throughout (`E1`, `B1`) —
see CLAUDE.md, "App boundary".
"""

import datetime

import pytest

from autoshift.rota.cycle import (
	FREQUENCY_WEEKS,
	WEEKDAY_INDEX,
	Rota,
	Tenure,
	anchor_cutoff,
	backdated_anchor,
	monday_of,
	occurrences,
)

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)

#: A Monday, so the anchor below is the Sunday before it.
WEEK_1 = datetime.date(2026, 8, 31)
WEEK_2 = WEEK_1 + datetime.timedelta(weeks=1)
WEEK_3 = WEEK_1 + datetime.timedelta(weeks=2)
WEEK_5 = WEEK_1 + datetime.timedelta(weeks=4)

#: zawin2frappe anchors a schedule on the Sunday before the first week it covers.
ANCHOR = WEEK_1 - datetime.timedelta(days=1)


def rota(weekdays, cycle=1, anchor=ANCHOR, shift_type="AM", until=None) -> Rota:
	return Rota(
		assignment="SSA1",
		employee="E1",
		company="C1",
		shift_type=shift_type,
		shift_location="L1",
		weekdays=frozenset(weekdays),
		cycle_weeks=cycle,
		anchor=anchor,
		until=until,
	)


def weeks_of(days) -> list[datetime.date]:
	return sorted({monday_of(day) for day in days})


def test_weekly_schedule_fires_every_week():
	days = occurrences(
		rota([MON, WED]), WEEK_1, WEEK_1 + datetime.timedelta(weeks=4) - datetime.timedelta(days=1)
	)
	assert weeks_of(days) == [WEEK_1, WEEK_2, WEEK_3, WEEK_1 + datetime.timedelta(weeks=3)]
	assert {day.weekday() for day in days} == {MON, WED}


def test_fortnightly_schedule_fires_on_alternate_weeks():
	days = occurrences(rota([TUE], cycle=2), WEEK_1, WEEK_5 + datetime.timedelta(days=6))
	assert weeks_of(days) == [WEEK_1, WEEK_3, WEEK_5]


def test_phase_holds_however_far_out_you_ask():
	"""The bug this replaces: HRMS re-anchors mid-pattern and drifts toward weekly.

	Asking for the whole span at once and asking week by week must agree, because
	nothing here carries state between calls.
	"""
	settled = rota([THU], cycle=4)
	whole = occurrences(settled, WEEK_1, WEEK_1 + datetime.timedelta(weeks=13) - datetime.timedelta(days=1))
	piecewise = [
		day
		for index in range(13)
		for day in occurrences(
			settled,
			WEEK_1 + datetime.timedelta(weeks=index),
			WEEK_1 + datetime.timedelta(weeks=index, days=6),
		)
	]
	assert whole == piecewise
	assert weeks_of(whole) == [
		WEEK_1,
		WEEK_5,
		WEEK_1 + datetime.timedelta(weeks=8),
		WEEK_1 + datetime.timedelta(weeks=12),
	]


def test_the_anchor_is_a_handover_boundary():
	"""Nothing is generated on or before `create_shifts_after`.

	Everything up to it belongs to whoever wrote the records already on the books
	— the import, usually — and generating over them would double-book the week.
	"""
	late = ANCHOR + datetime.timedelta(days=10)
	days = occurrences(rota(range(7), anchor=late), WEEK_1, WEEK_3 + datetime.timedelta(days=6))
	assert days and min(days) == late + datetime.timedelta(days=1)


def test_a_window_entirely_before_the_boundary_yields_nothing():
	assert occurrences(rota([MON], anchor=WEEK_3), WEEK_1, WEEK_2) == []


def test_a_schedule_with_no_weekdays_yields_nothing():
	assert occurrences(rota([]), WEEK_1, WEEK_5) == []


def test_an_empty_window_yields_nothing():
	assert occurrences(rota([MON]), WEEK_2, WEEK_1) == []


def test_without_an_anchor_the_window_supplies_the_phase():
	"""A hand-made schedule with no `create_shifts_after` still has to pick a phase.

	The window's own first week is the only defensible one: there is nothing else
	to count from, and it makes the first week asked for a week that fires.
	"""
	days = occurrences(rota([WED], cycle=2, anchor=None), WEEK_1, WEEK_5 + datetime.timedelta(days=6))
	assert weeks_of(days) == [WEEK_1, WEEK_3, WEEK_5]


def test_a_window_starting_mid_cycle_keeps_the_anchor_s_phase():
	"""Asking about week 2 of a fortnightly rota answers "nothing", not "everything".

	The phase is counted off the anchor, so a window that opens on an off week has
	to stay off — this is precisely where re-anchoring goes wrong.
	"""
	settled = rota([TUE], cycle=2)
	assert occurrences(settled, WEEK_2, WEEK_2 + datetime.timedelta(days=6)) == []
	assert occurrences(settled, WEEK_3, WEEK_3 + datetime.timedelta(days=6)) == [
		WEEK_3 + datetime.timedelta(days=1)
	]


@pytest.mark.parametrize("cycle", [0, None])
def test_a_missing_cycle_length_reads_as_weekly(cycle):
	days = occurrences(rota([FRI], cycle=cycle), WEEK_1, WEEK_3 + datetime.timedelta(days=6))
	assert weeks_of(days) == [WEEK_1, WEEK_2, WEEK_3]


def test_frequency_and_weekday_tables_match_hrms():
	"""These two are read straight off HRMS's own field options.

	`Shift Schedule.frequency` is a Select and `Assignment Rule Day` a Link table;
	a value drifting out of step here would silently mis-date a whole rota.
	"""
	assert FREQUENCY_WEEKS == {
		"Every Week": 1,
		"Every 2 Weeks": 2,
		"Every 3 Weeks": 3,
		"Every 4 Weeks": 4,
	}
	assert [name for name, _ in sorted(WEEKDAY_INDEX.items(), key=lambda kv: kv[1])] == [
		"Monday",
		"Tuesday",
		"Wednesday",
		"Thursday",
		"Friday",
		"Saturday",
		"Sunday",
	]


def test_is_rota_marks_what_hrms_cannot_run():
	assert not rota([MON]).is_rota
	assert rota([MON], cycle=2).is_rota


# ── backdating an anchor ─────────────────────────────────────────────────────


@pytest.mark.parametrize("cycle", [1, 2, 3, 4])
def test_backdating_keeps_the_phase(cycle):
	"""Moved back by whole cycles, a rota fires on exactly the same days after its
	old boundary — it only gains the weeks before it."""
	late = ANCHOR + datetime.timedelta(weeks=5)
	cutoff = ANCHOR - datetime.timedelta(days=3)
	early = backdated_anchor(late, cycle, cutoff)
	assert early <= cutoff
	assert (late - early).days % (7 * cycle) == 0
	assert early > cutoff - datetime.timedelta(weeks=cycle), "moved back no further than needed"

	first, last = ANCHOR - datetime.timedelta(weeks=8), ANCHOR + datetime.timedelta(weeks=16)
	before = occurrences(rota([TUE, THU], cycle=cycle, anchor=late), first, last)
	after = occurrences(rota([TUE, THU], cycle=cycle, anchor=early), first, last)
	assert [day for day in after if day > late] == before
	assert min(after) < min(before)


def test_an_anchor_already_early_enough_is_left_alone():
	assert backdated_anchor(ANCHOR, 4, ANCHOR) == ANCHOR
	assert backdated_anchor(ANCHOR, 4, ANCHOR + datetime.timedelta(days=30)) == ANCHOR
	assert backdated_anchor(None, 4, ANCHOR) is None


def test_the_cutoff_leaves_four_weeks_before_today():
	today = WEEK_3 + datetime.timedelta(days=2)
	assert anchor_cutoff(today) == today - datetime.timedelta(weeks=4)


# ── the interval: create_shifts_after .. custom_create_shifts_until ──────────


def test_a_rota_stops_after_its_end_date():
	"""A superseded pattern keeps describing the weeks it ran and none after — which is
	what lets the Rota Editor end one rather than rewrite or delete it."""
	window_end = WEEK_5 + datetime.timedelta(days=6)
	open_ended = occurrences(rota([MON, WED]), WEEK_1, window_end)
	ended = occurrences(rota([MON, WED], until=WEEK_3 - datetime.timedelta(days=1)), WEEK_1, window_end)

	assert ended == [day for day in open_ended if day < WEEK_3]
	assert weeks_of(ended) == [WEEK_1, WEEK_2]


def test_an_end_date_mid_week_cuts_that_week_short():
	"""The end is a day, not a week: a pattern ended on Tuesday worked that Tuesday."""
	days = occurrences(rota([MON, WED, FRI], until=WEEK_1 + datetime.timedelta(days=2)), WEEK_1, WEEK_3)

	assert days == [WEEK_1, WEEK_1 + datetime.timedelta(days=2)]


def test_a_rota_ended_before_the_window_covers_nothing():
	assert occurrences(rota([MON, WED], until=ANCHOR), WEEK_1, WEEK_5) == []


def test_an_end_date_never_changes_the_phase():
	"""Ending a 4-week rota clips its days; it does not re-anchor the ones that remain,
	which is exactly what moving `create_shifts_after` instead would have done."""
	window_end = WEEK_5 + datetime.timedelta(weeks=8)
	full = occurrences(rota([TUE], cycle=4), WEEK_1, window_end)
	clipped = occurrences(rota([TUE], cycle=4, until=WEEK_5 + datetime.timedelta(days=6)), WEEK_1, window_end)

	assert clipped == [day for day in full if day <= WEEK_5 + datetime.timedelta(days=6)]
	assert len(clipped) == 2  # week 1 and week 5, the phase untouched


# ── Tenure ───────────────────────────────────────────────────────────────────


def test_tenure_is_inclusive_at_both_ends():
	tenure = Tenure(joined=WEEK_1, relieved=WEEK_2)

	assert tenure.covers(WEEK_1)
	assert tenure.covers(WEEK_2)
	assert not tenure.covers(WEEK_1 - datetime.timedelta(days=1))
	assert not tenure.covers(WEEK_2 + datetime.timedelta(days=1))


def test_tenure_with_open_ends_covers_everything_beyond_them():
	assert Tenure().covers(WEEK_5)
	assert Tenure(joined=WEEK_2).covers(WEEK_5)
	assert Tenure(relieved=WEEK_2).covers(WEEK_1)


def test_a_leaver_rota_is_clipped_at_the_relieving_date():
	"""The rota runs on; the person does not. Clipping keeps the phase of what remains."""
	days = occurrences(rota([TUE], cycle=2), WEEK_1, WEEK_5 + datetime.timedelta(days=6))
	relieved = WEEK_3 + datetime.timedelta(days=1)  # the Tuesday of week 3, still worked

	assert Tenure(relieved=relieved).clip(days) == [day for day in days if day <= relieved]
	assert Tenure(relieved=relieved).clip(days)[-1] == relieved
