import pytest

from backend.draft_state import DRAFT_SEQUENCE, DraftStateError, DraftStateMachine


CHAMPION_IDS = {"Azir", "C9_PICK", "T1_PICK"} | {
    f"CHAMPION_{index}" for index in range(100)
}
TEAM_IDS = {"C9", "T1"}


def create_machine():
    return DraftStateMachine(CHAMPION_IDS, TEAM_IDS)


def submit_complete_game(machine, overrides=None, start_index=0):
    overrides = overrides or {}
    for step in range(20):
        champion_id = overrides.get(step, f"CHAMPION_{start_index + step}")
        machine.submit_action(champion_id)


def test_draft_sequence_has_exact_twenty_turn_snake_order():
    assert len(DRAFT_SEQUENCE) == 20
    assert [(turn.side, turn.action, turn.slot) for turn in DRAFT_SEQUENCE] == [
        ("blue", "ban", 1),
        ("red", "ban", 1),
        ("blue", "ban", 2),
        ("red", "ban", 2),
        ("blue", "ban", 3),
        ("red", "ban", 3),
        ("blue", "pick", 1),
        ("red", "pick", 1),
        ("red", "pick", 2),
        ("blue", "pick", 2),
        ("blue", "pick", 3),
        ("red", "pick", 3),
        ("red", "ban", 4),
        ("blue", "ban", 4),
        ("blue", "ban", 5),
        ("red", "ban", 5),
        ("red", "pick", 4),
        ("blue", "pick", 4),
        ("blue", "pick", 5),
        ("red", "pick", 5),
    ]


def test_game_one_bans_are_legal_in_game_two():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)
    submit_complete_game(machine, {0: "Azir"})

    machine.advance_game()
    snapshot = machine.submit_action("Azir")

    assert snapshot["current_game_number"] == 2
    assert snapshot["games"][1]["blue_bans"] == ["Azir"]
    assert "Azir" not in snapshot["locked_blue"]
    assert "Azir" not in snapshot["locked_red"]


def test_hard_fearless_locks_previous_picks_for_both_sides_but_not_bans():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)
    submit_complete_game(machine, {0: "Azir", 6: "C9_PICK", 7: "T1_PICK"})

    snapshot = machine.advance_game()
    game_one = snapshot["games"][0]
    all_picks = set(game_one["blue_picks"] + game_one["red_picks"])

    assert set(snapshot["locked_blue"]) == all_picks
    assert set(snapshot["locked_red"]) == all_picks
    assert len(snapshot["locked_blue"]) == 10
    assert "Azir" not in all_picks
    with pytest.raises(DraftStateError, match="locked"):
        machine.submit_action("C9_PICK")


def test_soft_fearless_locks_follow_team_after_swap_sides():
    machine = create_machine()
    machine.reset_series("C9", "T1", "soft", 3)
    submit_complete_game(machine, {6: "C9_PICK", 7: "T1_PICK"})
    machine.advance_game()

    swapped = machine.swap_sides()
    game_one = swapped["games"][0]

    assert swapped["blue_team_id"] == "T1"
    assert swapped["red_team_id"] == "C9"
    assert set(swapped["locked_blue"]) == set(game_one["red_picks"])
    assert set(swapped["locked_red"]) == set(game_one["blue_picks"])
    with pytest.raises(DraftStateError, match="locked"):
        machine.submit_action("T1_PICK")
    assert machine.submit_action("C9_PICK")["games"][1]["blue_bans"] == ["C9_PICK"]


def test_undo_reverses_last_action_and_recomputes_derived_state():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)
    machine.submit_action("Azir")
    machine.submit_action("CHAMPION_1")

    snapshot = machine.undo_last_action()

    assert snapshot["step_index"] == 1
    assert snapshot["next_turn"] == {"side": "red", "action": "ban", "slot": 1}
    assert snapshot["unavailable_now"] == ["Azir"]
    assert snapshot["games"][0]["red_bans"] == []


def test_undo_at_start_of_any_game_is_safe_noop():
    machine = create_machine()
    initial = machine.reset_series("C9", "T1", "hard", 3)
    assert machine.undo_last_action() == initial

    submit_complete_game(machine)
    game_two = machine.advance_game()
    assert machine.undo_last_action() == game_two


def test_side_swap_is_only_allowed_at_start_of_upcoming_game():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)
    with pytest.raises(DraftStateError, match="upcoming game"):
        machine.swap_sides()

    machine.submit_action("Azir")
    with pytest.raises(DraftStateError, match="before the draft starts"):
        machine.swap_sides()


@pytest.mark.parametrize(
    ("team_a", "team_b", "mode", "best_of"),
    [
        ("C9", "C9", "hard", 3),
        ("missing", "T1", "hard", 3),
        ("C9", "T1", "unknown", 3),
        ("C9", "T1", "hard", 7),
        ("C9", "T1", "hard", 3.0),
        ("C9", "T1", "hard", True),
    ],
)
def test_reset_rejects_invalid_series_parameters(team_a, team_b, mode, best_of):
    machine = create_machine()

    with pytest.raises(DraftStateError):
        machine.reset_series(team_a, team_b, mode, best_of)

    assert machine.snapshot() is None


def test_submit_validates_champion_and_current_game_duplicates():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)

    with pytest.raises(DraftStateError, match="catalog"):
        machine.submit_action("not-a-champion")
    machine.submit_action("Azir")
    with pytest.raises(DraftStateError, match="unavailable"):
        machine.submit_action("Azir")


def test_advance_requires_complete_game_and_respects_best_of():
    machine = create_machine()
    machine.reset_series("C9", "T1", "hard", 3)
    with pytest.raises(DraftStateError, match="complete"):
        machine.advance_game()

    submit_complete_game(machine)
    with pytest.raises(DraftStateError, match="Draft complete"):
        machine.submit_action("Azir")
    completed_game = machine.snapshot()
    with pytest.raises(DraftStateError, match="winner"):
        machine.advance_game("tie")
    assert machine.snapshot() == completed_game

    second_game = machine.advance_game("blue")
    assert second_game["games"][0]["winner"] == "blue"
    assert second_game["current_game_number"] == 2

    machine.reset_series("C9", "T1", "hard", 3)
    for game_number in range(3):
        submit_complete_game(machine, start_index=game_number * 20)
        snapshot = machine.snapshot()
        if game_number < 2:
            machine.advance_game()
        else:
            with pytest.raises(DraftStateError, match="best-of"):
                machine.advance_game()
            assert machine.snapshot() == snapshot


def test_snapshot_is_detached_from_machine_state():
    machine = create_machine()
    snapshot = machine.reset_series("C9", "T1", "hard", 3)
    snapshot["games"][0]["blue_bans"].append("corruption")
    snapshot["games"].append({"blue_bans": ["corruption"]})
    snapshot["locked_blue"].append("corruption")

    fresh_snapshot = machine.snapshot()

    assert fresh_snapshot["games"] == [
        {
            "blue_team_id": "C9",
            "red_team_id": "T1",
            "blue_bans": [],
            "red_bans": [],
            "blue_picks": [],
            "red_picks": [],
            "winner": None,
        }
    ]
    assert fresh_snapshot["locked_blue"] == []


def test_restore_rebuilds_series_and_rejects_tampered_snapshots():
    machine = create_machine()
    machine.reset_series("C9", "T1", "soft", 5)
    submit_complete_game(machine, {6: "C9_PICK", 7: "T1_PICK"})
    machine.advance_game("blue")
    machine.swap_sides()
    machine.submit_action("Azir")
    saved = machine.snapshot()

    restored_machine = create_machine()
    assert restored_machine.restore(saved) == saved

    tampered_lock = restorable = restored_machine.snapshot()
    tampered_lock = {**restorable, "games": [dict(restorable["games"][0]), {**restorable["games"][1], "blue_bans": ["T1_PICK"]}]}
    with pytest.raises(DraftStateError, match="locked"):
        restored_machine.restore(tampered_lock)
    assert restored_machine.snapshot() == saved

    misaligned = {**saved, "games": [dict(saved["games"][0]), {**saved["games"][1], "blue_bans": [], "blue_picks": ["Azir"]}]}
    with pytest.raises(DraftStateError, match="turn order"):
        restored_machine.restore(misaligned)
    assert restored_machine.snapshot() == saved

    assert restored_machine.restore(None) is None
    assert restored_machine.snapshot() is None