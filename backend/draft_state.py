from typing import Dict, List, Literal, Set
from pydantic import BaseModel

# Standard pro LoL 20-step pick/ban sequence
DRAFT_SEQUENCE = [
    ("blue", "ban", 1), ("red", "ban", 1), ("blue", "ban", 2),
    ("red", "ban", 2), ("blue", "ban", 3), ("red", "ban", 3),
    ("blue", "pick", 1), ("red", "pick", 1), ("red", "pick", 2),
    ("blue", "pick", 2), ("blue", "pick", 3), ("red", "pick", 3),
    ("red", "ban", 4), ("blue", "ban", 4), ("red", "ban", 5),
    ("blue", "ban", 5),
    ("red", "pick", 4), ("blue", "pick", 4), ("blue", "pick", 5),
    ("red", "pick", 5),
]

class GameDraft(BaseModel):
    blue_bans: List[str] = []
    red_bans: List[str] = []
    blue_picks: List[str] = []
    red_picks: List[str] = []

class SeriesState:
    def __init__(self, blue_team: str, red_team: str, mode: Literal["hard", "soft"] = "hard"):
        self.blue_team = blue_team
        self.red_team = red_team
        self.mode = mode  # "hard" locks for both teams; "soft" locks per team
        self.games: List[GameDraft] = [GameDraft()]
        self.current_game_idx = 0

    @property
    def current_game(self) -> GameDraft:
        return self.games[self.current_game_idx]

    @property
    def step_index(self) -> int:
        g = self.current_game
        return len(g.blue_bans) + len(g.red_bans) + len(g.blue_picks) + len(g.red_picks)

    def get_locked_champions(self, team_side: Literal["blue", "red"]) -> Set[str]:
        """Returns champions locked out from previous games under Fearless rules."""
        locked: Set[str] = set()
        for g in self.games[:self.current_game_idx]:
            if self.mode == "hard":
                locked.update(g.blue_picks)
                locked.update(g.red_picks)
            else:
                locked.update(g.blue_picks if team_side == "blue" else g.red_picks)
        return locked

    def get_unavailable_this_game(self, team_side: Literal["blue", "red"]) -> Set[str]:
        g = self.current_game
        used_now = set(g.blue_bans + g.red_bans + g.blue_picks + g.red_picks)
        return used_now.union(self.get_locked_champions(team_side))

    def make_action(self, champion: str) -> Dict:
        if self.step_index >= len(DRAFT_SEQUENCE):
            raise ValueError("Current game draft is complete. Advance to next game.")

        side, action, _ = DRAFT_SEQUENCE[self.step_index]
        unavailable = self.get_unavailable_this_game(side)
        if champion in unavailable:
            raise ValueError(f"{champion} is already picked, banned, or Fearless-locked.")

        g = self.current_game
        if side == "blue" and action == "ban":
            g.blue_bans.append(champion)
        elif side == "red" and action == "ban":
            g.red_bans.append(champion)
        elif side == "blue" and action == "pick":
            g.blue_picks.append(champion)
        else:
            g.red_picks.append(champion)

        return self.to_dict()

    def advance_game(self) -> Dict:
        if len(self.games) >= 5:
            raise ValueError("Maximum Bo5 series length reached.")
        self.games.append(GameDraft())
        self.current_game_idx += 1
        return self.to_dict()

    def calculate_pool_squeeze(self, team_data: Dict, side: Literal["blue", "red"]) -> List[Dict]:
        unavailable = self.get_unavailable_this_game(side)
        alerts = []
        for role, info in team_data["roster"].items():
            remaining = [p for p in info["pool"] if p["champion"] not in unavailable]
            if len(remaining) <= 2:
                status = "critical" if len(remaining) <= 1 else "warning"
                top_target = remaining[0]["champion"] if remaining else "None left"
                alerts.append({
                    "role": role,
                    "player": info["player"],
                    "remaining_count": len(remaining),
                    "remaining_champions": remaining,
                    "status": status,
                    "recommendation": f"Ban {top_target} to force {info['player']} off comfort."
                })
        return alerts

    def to_dict(self) -> Dict:
        next_turn = None
        if self.step_index < len(DRAFT_SEQUENCE):
            side, action, slot = DRAFT_SEQUENCE[self.step_index]
            next_turn = {"side": side, "action": action, "slot": slot}

        return {
            "blue_team": self.blue_team,
            "red_team": self.red_team,
            "mode": self.mode,
            "game_number": self.current_game_idx + 1,
            "next_turn": next_turn,
            "locked_blue": sorted(list(self.get_locked_champions("blue"))),
            "locked_red": sorted(list(self.get_locked_champions("red"))),
            "current_game": self.current_game.model_dump(),
        }