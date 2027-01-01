import pytest

from backend.analytics import ROLES
from backend.draft_state import DraftStateError, DraftStateMachine


FILLERS = [f"F{index}" for index in range(60)]


def champion(*roles):
    return {"roles": list(roles)}


def entry(champion_id, games=10, win_rate=0.6, is_comfort=True):
    return {"champion_id": champion_id, "games": games, "win_rate": win_rate, "is_comfort": is_comfort}


def team(**pools):
    return {"roster": {role: {"player_name": f"{role} player", "pool": pools.get(role, [])} for role in ROLES}}


def create_machine(blue=None, red=None, mode="hard", **champions):
    catalog = {champion_id: champion() for champion_id in FILLERS}
    catalog.update(champions)
    machine = DraftStateMachine(catalog, {"C9": blue or team(), "T1": red or team()})
    machine.reset_series("C9", "T1", mode, 3)
    return machine


def submit(machine, count, overrides=None):
    overrides = overrides or {}
    for _ in range(count):
        state = machine.snapshot()
        step = state["step_index"]
        offset = (state["current_game_number"] - 1) * 20
        machine.submit_action(overrides.get(step, FILLERS[offset + step]))


def alert_for(analysis, team_id, role):
    return next(item for item in analysis["squeeze_alerts"][team_id] if item["role"] == role)


@pytest.mark.parametrize(
    ("count", "status"), [(0, "critical"), (1, "critical"), (2, "warning"), (3, "safe")]
)
def test_squeeze_status_by_remaining_comfort_picks(count, status):
    ids = ["A", "B", "C"][:count]
    pool = [entry(item) for item in ids] + [entry("D", is_comfort=False)]
    machine = create_machine(red=team(Mid=pool), **{item: champion("Mid") for item in "ABCD"})

    alert = alert_for(machine.analyze(), "T1", "Mid")

    assert alert["status"] == status
    assert alert["remaining_count"] == count


def test_unavailable_and_locked_champions_leave_the_comfort_pool():
    red = team(Mid=[entry("A"), entry("B"), entry("C")])
    machine = create_machine(red=red, A=champion("Mid"), B=champion("Mid"), C=champion("Mid"))
    submit(machine, 20, {6: "A", 0: "B"})
    assert alert_for_remaining(machine) == ["C"]

    machine.advance_game()
    assert alert_for_remaining(machine) == ["B", "C"]

    machine.submit_action("C")
    assert alert_for_remaining(machine) == ["B"]


def alert_for_remaining(machine):
    alerts = machine.analyze()["squeeze_alerts"]["T1"]
    return next((item["remaining_champions"] for item in alerts if item["role"] == "Mid"), [])


def test_soft_fearless_comfort_locks_follow_the_team():
    pool = [entry("A")]
    machine = create_machine(blue=team(Mid=pool), red=team(Mid=pool), mode="soft", A=champion("Mid"))
    submit(machine, 20, {6: "A"})
    machine.advance_game()
    machine.swap_sides()

    analysis = machine.analyze()

    assert alert_for(analysis, "C9", "Mid")["remaining_count"] == 0
    assert alert_for(analysis, "T1", "Mid")["remaining_count"] == 1


def test_alerts_rank_by_remaining_picks_then_pick_weight():
    red = team(
        Top=[entry("A", games=5)],
        Jungle=[entry("B", games=20)],
        Mid=[entry("C"), entry("D")],
        ADC=[],
        Support=[entry("A", games=1, win_rate=1.0)],
    )
    machine = create_machine(red=red, **{item: champion() for item in "ABCD"})

    alerts = machine.analyze()["squeeze_alerts"]["T1"]

    assert [item["role"] for item in alerts] == ["ADC", "Jungle", "Top", "Support", "Mid"]
    assert alerts[0]["message"] == "Pool Exhausted — Forced Off-Meta"


def test_flex_pick_is_pruned_when_another_pick_fills_a_role_and_restored_on_undo():
    machine = create_machine(Flex=champion("Top", "Mid"), Pure=champion("Mid"))
    submit(machine, 7, {6: "Flex"})
    warning = machine.analyze()["flex_warnings"][0]
    assert warning["possible_roles"] == ["Top", "Mid"]
    assert warning["resolved"] is False

    submit(machine, 3, {9: "Pure"})
    analysis = machine.analyze()
    assert [(item["champion_id"], item["possible_roles"]) for item in analysis["flex_warnings"]] == [
        ("Flex", ["Top"])
    ]
    assert {item["role"] for item in analysis["squeeze_alerts"]["C9"]} == {"Jungle", "ADC", "Support"}

    machine.undo_last_action()
    assert machine.analyze()["flex_warnings"][0]["possible_roles"] == ["Top", "Mid"]


def test_two_flex_picks_sharing_roles_fill_both_without_resolving_either():
    machine = create_machine(X=champion("Top", "Mid"), Y=champion("Top", "Mid"))
    submit(machine, 10, {6: "X", 9: "Y"})

    analysis = machine.analyze()

    assert [item["possible_roles"] for item in analysis["flex_warnings"]] == [["Top", "Mid"]] * 2
    assert {item["role"] for item in analysis["squeeze_alerts"]["C9"]} == {"Jungle", "ADC", "Support"}


def test_ban_value_math_reason_and_top_three():
    red = team(
        Mid=[entry("A", games=14, win_rate=0.71), entry("B"), entry("C")],
        Top=[entry("Flex"), entry("D", games=1, win_rate=1.0), entry("E"), entry("G")],
    )
    champions = {item: champion("Mid") for item in "ABCDEG"}
    machine = create_machine(red=red, Flex=champion("Top", "Mid"), **champions)

    bans = machine.analyze()["ban_recommendations"]

    assert [item["champion_id"] for item in bans] == ["Flex", "A", "B"]
    assert bans[0]["ban_value"] == pytest.approx(0.6 * 10 + 15)
    assert bans[1]["ban_value"] == pytest.approx(0.71 * 14)
    assert bans[1]["reason"] == "Targets Mid player; 71% WR across 14 games"


def test_squeeze_bonus_and_small_sample_dampening():
    red = team(Mid=[entry("A", games=14, win_rate=0.71), entry("B", games=1, win_rate=1.0)])
    machine = create_machine(red=red, A=champion("Mid"), B=champion("Mid"))

    bans = machine.analyze()["ban_recommendations"]

    assert [item["champion_id"] for item in bans] == ["A", "B"]
    assert bans[0]["ban_value"] == pytest.approx(0.71 * 14 + 50)
    assert bans[0]["reason"] == "Drops Mid player to 1 comfort pick; 71% WR across 14 games"
    assert bans[1]["base_value"] == pytest.approx(2 / 3)


def test_filled_role_is_not_a_ban_target_and_pick_phase_has_no_bans():
    red = team(Mid=[entry("A")], Top=[entry("B")])
    machine = create_machine(red=red, A=champion("Mid"), B=champion("Top"), Pure=champion("Mid"))
    submit(machine, 7)
    assert machine.analyze()["ban_recommendations"] == []

    submit(machine, 6, {7: "Pure"})
    assert machine.snapshot()["next_turn"] == {"side": "blue", "action": "ban", "slot": 4}
    assert [item["champion_id"] for item in machine.analyze()["ban_recommendations"]] == ["B"]


def test_soft_fearless_never_recommends_a_ban_the_referee_would_reject():
    machine = create_machine(red=team(Mid=[entry("A")]), mode="soft", A=champion("Mid"))
    submit(machine, 20, {6: "A"})
    machine.advance_game()

    analysis = machine.analyze()

    assert alert_for(analysis, "T1", "Mid")["remaining_count"] == 1
    assert analysis["ban_recommendations"] == []


def test_exhausted_pools_and_completed_draft_are_handled():
    machine = create_machine()
    assert machine.analyze()["ban_recommendations"] == []

    submit(machine, 20)
    analysis = machine.analyze()

    assert analysis["ban_recommendations"] == []
    assert analysis["flex_warnings"] == []


def test_analyze_requires_catalogs_keyed_by_id():
    machine = DraftStateMachine({"A"}, {"C9", "T1"})
    machine.reset_series("C9", "T1", "hard", 3)

    with pytest.raises(DraftStateError, match="keyed by ID"):
        machine.analyze()
