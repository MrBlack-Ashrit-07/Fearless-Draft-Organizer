from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from uuid import uuid4

from .analytics import analyze_draft


@dataclass(frozen=True)
class DraftTurn:
    side: str
    action: str
    slot: int


DRAFT_SEQUENCE = (
    DraftTurn("blue", "ban", 1),
    DraftTurn("red", "ban", 1),
    DraftTurn("blue", "ban", 2),
    DraftTurn("red", "ban", 2),
    DraftTurn("blue", "ban", 3),
    DraftTurn("red", "ban", 3),
    DraftTurn("blue", "pick", 1),
    DraftTurn("red", "pick", 1),
    DraftTurn("red", "pick", 2),
    DraftTurn("blue", "pick", 2),
    DraftTurn("blue", "pick", 3),
    DraftTurn("red", "pick", 3),
    DraftTurn("red", "ban", 4),
    DraftTurn("blue", "ban", 4),
    DraftTurn("blue", "ban", 5),
    DraftTurn("red", "ban", 5),
    DraftTurn("red", "pick", 4),
    DraftTurn("blue", "pick", 4),
    DraftTurn("blue", "pick", 5),
    DraftTurn("red", "pick", 5),
)


@dataclass(frozen=True)
class GameDraft:
    blue_team_id: str
    red_team_id: str
    blue_bans: tuple[str, ...] = ()
    red_bans: tuple[str, ...] = ()
    blue_picks: tuple[str, ...] = ()
    red_picks: tuple[str, ...] = ()
    winner: str | None = None


@dataclass(frozen=True)
class _SeriesState:
    series_id: str
    mode: str
    best_of: int
    current_game_number: int
    games: tuple[GameDraft, ...]


class DraftStateError(ValueError):
    """Raised when a draft command violates the current series rules."""


def _catalog_ids(catalog, name):
    if isinstance(catalog, Mapping):
        ids = set(catalog)
    elif isinstance(catalog, Iterable) and not isinstance(catalog, (str, bytes)):
        ids = set(catalog)
    else:
        raise TypeError(f"{name} must be a mapping or an iterable of IDs")

    if not all(isinstance(item, str) and item for item in ids):
        raise ValueError(f"{name} IDs must be non-empty strings")
    return frozenset(ids)


def _field_for(turn):
    suffix = "bans" if turn.action == "ban" else "picks"
    return f"{turn.side}_{suffix}"


class DraftStateMachine:
    """Validate series draft commands and expose detached state snapshots."""

    def __init__(self, champion_catalog, team_catalog):
        self._champion_ids = _catalog_ids(champion_catalog, "champion catalog")
        self._team_ids = _catalog_ids(team_catalog, "team catalog")
        self._champions = champion_catalog if isinstance(champion_catalog, Mapping) else None
        self._teams = team_catalog if isinstance(team_catalog, Mapping) else None
        self._series = None

    def reset_series(self, team_a, team_b, mode, best_of):
        if not isinstance(team_a, str) or team_a not in self._team_ids:
            raise DraftStateError(f"Unknown team ID: {team_a!r}")
        if not isinstance(team_b, str) or team_b not in self._team_ids:
            raise DraftStateError(f"Unknown team ID: {team_b!r}")
        if team_a == team_b:
            raise DraftStateError("A team cannot play against itself")
        if mode not in ("hard", "soft"):
            raise DraftStateError("mode must be 'hard' or 'soft'")
        if type(best_of) is not int or best_of not in (3, 5):
            raise DraftStateError("best_of must be 3 or 5")

        self._series = _SeriesState(
            series_id=str(uuid4()),
            mode=mode,
            best_of=best_of,
            current_game_number=1,
            games=(GameDraft(blue_team_id=team_a, red_team_id=team_b),),
        )
        return self.snapshot()

    def submit_action(self, champion_id):
        series = self._require_series()
        game = series.games[-1]
        step_index = self._step_index(game)

        if step_index >= len(DRAFT_SEQUENCE):
            raise DraftStateError("Draft complete — advance to next game.")
        if not isinstance(champion_id, str) or champion_id not in self._champion_ids:
            raise DraftStateError(f"Champion ID is not in the catalog: {champion_id!r}")

        unavailable = self._unavailable_now(game, step_index)
        if champion_id in unavailable:
            raise DraftStateError(f"Champion {champion_id!r} is unavailable in this game")

        turn = DRAFT_SEQUENCE[step_index]
        locked_blue, locked_red = self._locked_champions(series)
        locked = locked_blue if turn.side == "blue" else locked_red
        if champion_id in locked:
            raise DraftStateError(f"Champion {champion_id!r} is locked for {turn.side}")

        field = _field_for(turn)
        updated_game = replace(game, **{field: getattr(game, field) + (champion_id,)})
        self._replace_current_game(updated_game)
        return self.snapshot()

    def undo_last_action(self):
        series = self._require_series()
        game = series.games[-1]
        step_index = self._step_index(game)
        if step_index == 0:
            return self.snapshot()

        turn = DRAFT_SEQUENCE[step_index - 1]
        field = _field_for(turn)
        updated_game = replace(game, **{field: getattr(game, field)[:-1]})
        self._replace_current_game(updated_game)
        return self.snapshot()

    def advance_game(self, winner=None):
        series = self._require_series()
        game = series.games[-1]
        if self._step_index(game) != len(DRAFT_SEQUENCE):
            raise DraftStateError("The current game draft is not complete")
        if series.current_game_number >= series.best_of:
            raise DraftStateError("Cannot advance beyond the best-of limit")
        if winner not in (None, "blue", "red"):
            raise DraftStateError("winner must be 'blue', 'red', or None")

        finished_game = replace(game, winner=winner)
        next_game = GameDraft(
            blue_team_id=game.blue_team_id,
            red_team_id=game.red_team_id,
        )
        self._series = replace(
            series,
            current_game_number=series.current_game_number + 1,
            games=series.games[:-1] + (finished_game, next_game),
        )
        return self.snapshot()

    def swap_sides(self):
        series = self._require_series()
        game = series.games[-1]
        if self._step_index(game) != 0:
            raise DraftStateError("Sides can only be swapped before the draft starts")
        if series.current_game_number == 1:
            raise DraftStateError("Sides can only be swapped for an upcoming game")

        updated_game = replace(
            game,
            blue_team_id=game.red_team_id,
            red_team_id=game.blue_team_id,
        )
        self._replace_current_game(updated_game)
        return self.snapshot()

    def restore(self, snapshot):
        """Validate and load a previously saved snapshot, or clear if None."""
        if snapshot is None:
            self._series = None
            return None
        if not isinstance(snapshot, Mapping):
            raise DraftStateError("Snapshot must be a mapping")

        series_id = snapshot.get("series_id")
        games = snapshot.get("games")
        if not isinstance(series_id, str) or not series_id.strip():
            raise DraftStateError("Snapshot series_id must be a non-empty string")
        if not isinstance(games, list) or not games:
            raise DraftStateError("Snapshot must contain at least one game")
        if snapshot.get("current_game_number", len(games)) != len(games):
            raise DraftStateError("Snapshot current_game_number does not match games")

        replayed = DraftStateMachine(self._champion_ids, self._team_ids)
        first = games[0]
        if not isinstance(first, Mapping):
            raise DraftStateError("Each game in snapshot must be a mapping")
        replayed.reset_series(
            first.get("blue_team_id"),
            first.get("red_team_id"),
            snapshot.get("mode"),
            snapshot.get("best_of"),
        )

        for index, game in enumerate(games):
            if not isinstance(game, Mapping):
                raise DraftStateError("Each game in snapshot must be a mapping")
            current = replayed._series.games[-1]
            teams = (game.get("blue_team_id"), game.get("red_team_id"))
            if index > 0 and teams == (current.red_team_id, current.blue_team_id):
                replayed.swap_sides()
            elif teams != (current.blue_team_id, current.red_team_id):
                raise DraftStateError("Snapshot game teams do not match series teams")

            lists = {}
            for side in ("blue", "red"):
                for suffix in ("bans", "picks"):
                    key = f"{side}_{suffix}"
                    value = game.get(key)
                    if not isinstance(value, list):
                        raise DraftStateError(f"Snapshot {key} must be a list")
                    lists[key] = value

            total = sum(len(items) for items in lists.values())
            if total > len(DRAFT_SEQUENCE):
                raise DraftStateError("Snapshot game exceeds 20 draft actions")
            is_last = index == len(games) - 1
            if not is_last and total != len(DRAFT_SEQUENCE):
                raise DraftStateError("Completed games in snapshot must have 20 actions")
            if is_last and game.get("winner") is not None:
                raise DraftStateError("Active game in snapshot cannot have a winner")

            expected_counts = {key: 0 for key in lists}
            for turn in DRAFT_SEQUENCE[:total]:
                expected_counts[_field_for(turn)] += 1
            if {key: len(items) for key, items in lists.items()} != expected_counts:
                raise DraftStateError("Snapshot draft lists do not align with turn order")

            for turn in DRAFT_SEQUENCE[:total]:
                replayed.submit_action(lists[_field_for(turn)][turn.slot - 1])
            if not is_last:
                replayed.advance_game(game.get("winner"))

        self._series = replace(replayed._series, series_id=series_id)
        return self.snapshot()

    def analyze(self):
        self._require_series()
        if self._champions is None or self._teams is None:
            raise DraftStateError("Analytics needs champion and team catalogs keyed by ID")
        return analyze_draft(self.snapshot(), self._teams, self._champions)

    def snapshot(self):
        if self._series is None:
            return None

        series = self._series
        game = series.games[-1]
        step_index = self._step_index(game)
        next_turn = None
        if step_index < len(DRAFT_SEQUENCE):
            turn = DRAFT_SEQUENCE[step_index]
            next_turn = {"side": turn.side, "action": turn.action, "slot": turn.slot}

        locked_blue, locked_red = self._locked_champions(series)
        return {
            "series_id": series.series_id,
            "mode": series.mode,
            "best_of": series.best_of,
            "blue_team_id": game.blue_team_id,
            "red_team_id": game.red_team_id,
            "current_game_number": series.current_game_number,
            "games": [self._game_snapshot(item) for item in series.games],
            "step_index": step_index,
            "next_turn": next_turn,
            "locked_blue": list(locked_blue),
            "locked_red": list(locked_red),
            "unavailable_now": self._unavailable_now(game, step_index),
        }

    @staticmethod
    def _game_snapshot(game):
        return {
            "blue_team_id": game.blue_team_id,
            "red_team_id": game.red_team_id,
            "blue_bans": list(game.blue_bans),
            "red_bans": list(game.red_bans),
            "blue_picks": list(game.blue_picks),
            "red_picks": list(game.red_picks),
            "winner": game.winner,
        }

    @staticmethod
    def _step_index(game):
        return sum(
            len(getattr(game, f"{side}_{suffix}"))
            for side in ("blue", "red")
            for suffix in ("bans", "picks")
        )

    @staticmethod
    def _unavailable_now(game, step_index):
        unavailable = []
        for turn in DRAFT_SEQUENCE[:step_index]:
            champion_id = getattr(game, _field_for(turn))[turn.slot - 1]
            if champion_id not in unavailable:
                unavailable.append(champion_id)
        return unavailable

    @staticmethod
    def _ordered_add(items, champion_id):
        if champion_id not in items:
            items.append(champion_id)

    def _locked_champions(self, series):
        current_game = series.games[-1]
        blue_locks = []
        red_locks = []
        soft_locks_by_team = {}

        for game in series.games[:-1]:
            for turn in DRAFT_SEQUENCE:
                if turn.action != "pick":
                    continue
                champion_id = getattr(game, _field_for(turn))[turn.slot - 1]
                if series.mode == "hard":
                    self._ordered_add(blue_locks, champion_id)
                    self._ordered_add(red_locks, champion_id)
                else:
                    team_id = getattr(game, f"{turn.side}_team_id")
                    team_locks = soft_locks_by_team.setdefault(team_id, [])
                    self._ordered_add(team_locks, champion_id)

        if series.mode == "soft":
            blue_locks = soft_locks_by_team.get(current_game.blue_team_id, [])
            red_locks = soft_locks_by_team.get(current_game.red_team_id, [])

        return blue_locks, red_locks

    def _replace_current_game(self, game):
        self._series = replace(self._series, games=self._series.games[:-1] + (game,))

    def _require_series(self):
        if self._series is None:
            raise DraftStateError("No active series; call reset_series first")
        return self._series