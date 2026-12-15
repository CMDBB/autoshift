"""Speculated staff (`optimizer/speculation.py`): expanding a hypothetical person's rota,
what makes one unusable, and that the package carries them without perturbing anybody
else's cache hits."""

from __future__ import annotations

import dataclasses
import datetime

from test_optimizer import pkg

from autoshift.optimizer import speculation
from autoshift.optimizer.types import DataPackage
from autoshift.rota.cycle import Rota, Tenure

MON = datetime.date(2027, 1, 4)  # a Monday


def day(offset: int) -> datetime.date:
	return MON + datetime.timedelta(days=offset)


def pattern(
	weekdays=(0,),
	cycle_weeks=1,
	anchor=None,
	until=None,
	role="R1",
	branch="B1",
	shift_type="AM",
	idx=1,
) -> speculation.Pattern:
	return speculation.Pattern(
		rota=Rota(
			assignment=f"S1#{idx}",
			employee="S1",
			company="C1",
			shift_type=shift_type,
			shift_location="L1",
			weekdays=frozenset(weekdays),
			cycle_weeks=cycle_weeks,
			anchor=anchor,
			until=until,
			scheduling_role=role,
		),
		branch=branch,
	)


def spec(patterns=(), roles=("R1",), joined=None, relieved=None) -> speculation.Speculation:
	return speculation.Speculation(
		name="S1",
		company="C1",
		fte=100.0,
		tenure=Tenure(joined=joined, relieved=relieved),
		roles=tuple(speculation.HeldRole(role=role) for role in roles),
		patterns=tuple(patterns),
	)


def days(n: int) -> list[datetime.date]:
	return [day(i) for i in range(n)]


# ── expansion ───────────────────────────────────────────────────────────────


def test_anchor_defaults_to_the_day_before_the_start():
	assert speculation.pattern_anchor(None, day(7)) == day(6)
	assert speculation.pattern_anchor(day(2), day(7)) == day(2)


def test_settled_expands_a_fortnightly_pattern_from_its_anchor():
	# anchored the Sunday before MON: weeks 0, 2, 4 are on
	found = speculation.settled(spec([pattern(cycle_weeks=2, anchor=day(-1))]), days(35))
	assert [d for _p, d in found] == [day(0), day(14), day(28)]


def test_settled_is_clipped_to_the_speculated_tenure():
	s = spec([pattern(weekdays=(0, 2))], joined=day(7), relieved=day(14))
	assert speculation.pattern_days(s, days(28)) == {day(7), day(9), day(14)}


def test_settled_only_returns_days_asked_about():
	# a horizon missing the Wednesday (a holiday nobody works) never sees it
	horizon = [d for d in days(7) if d != day(2)]
	assert speculation.pattern_days(spec([pattern(weekdays=(0, 2))]), horizon) == {day(0)}


def test_settled_keeps_patterns_apart():
	s = spec([pattern(weekdays=(0,), shift_type="AM", idx=1), pattern(weekdays=(0,), shift_type="PM", idx=2)])
	found = speculation.settled(s, days(1))
	assert sorted(p.rota.shift_type for p, _d in found) == ["AM", "PM"]


def test_a_tenure_outside_the_horizon_settles_nothing():
	assert speculation.settled(spec([pattern()], joined=day(30)), days(14)) == []


# ── validity ────────────────────────────────────────────────────────────────


def test_binding_roles_are_the_pattern_roles():
	s = spec([pattern(role="R1"), pattern(role="R2", idx=2)], roles=("R1", "R2", "R3"))
	assert speculation.binding_roles(s) == {"R1", "R2"}


def test_problems_name_a_pattern_role_not_held_and_a_location_without_branch():
	found = speculation.problems(spec([pattern(role="R2", branch=None)], roles=("R1",)))
	assert len(found) == 2
	assert any("R2" in sentence for sentence in found)
	assert any("no Branch" in sentence for sentence in found)


def test_a_speculation_without_a_rota_is_a_problem():
	assert speculation.problems(spec([]))


def test_a_sound_speculation_has_no_problems():
	assert speculation.problems(spec([pattern()])) == []


# ── slots ───────────────────────────────────────────────────────────────────


def test_slot_person_reads_either_field():
	assert speculation.slot_person({"employee": "E1", "staffing_speculation": None}) == "E1"
	assert speculation.slot_person({"employee": None, "staffing_speculation": "S1"}) == "S1"


# ── the package ─────────────────────────────────────────────────────────────


def test_no_speculation_keeps_the_hash():
	data = pkg()
	assert dataclasses.replace(data, speculative=frozenset()).input_hash() == data.input_hash()
	assert dataclasses.replace(data, speculative=frozenset({"E1"})).input_hash() != data.input_hash()


def test_speculative_survives_a_round_trip():
	data = pkg(speculative=frozenset({"E1"}))
	assert DataPackage.loads(data.dumps()).speculative == frozenset({"E1"})
	assert DataPackage.loads(pkg().dumps()).speculative == frozenset()
