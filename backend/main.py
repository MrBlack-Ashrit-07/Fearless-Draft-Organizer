"""HTTP API for the draft cockpit. Holds one series with optional disk persistence."""

import json
import logging
import os
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .coach_copilot import CoachCopilot
from .data_loader import DATA_DRAGON_VERSION, load_catalogs
from .draft_state import DraftStateError, DraftStateMachine


INDEX_FILE = Path(__file__).parent.parent / "frontend" / "index.html"
DEFAULT_STATE_FILE = Path(__file__).parent / "data" / ".series_state.json"

logger = logging.getLogger(__name__)

# In DRAFT_SEQUENCE order: a finished Game 1, then Game 2 bans that squeeze T1 Mid and C9 Support.
SAMPLE_GAME_ONE = (
    "Azir", "Gnar", "Jayce", "Syndra", "LeeSin", "Kalista",
    "Vi", "XinZhao", "Ryze", "Orianna", "Bard", "Karma",
    "Sylas", "Lucian", "Pantheon", "Ezreal",
    "Caitlyn", "KSante", "Jhin", "Ambessa",
)
SAMPLE_GAME_TWO = ("Azir", "Nami", "Akali", "Seraphine")


class ResetRequest(BaseModel):
    blue_team_id: str
    red_team_id: str
    mode: str = "hard"
    best_of: int = 5


class ActionRequest(BaseModel):
    champion_id: str


class AdvanceRequest(BaseModel):
    winner: str | None = None


def create_app(champions=None, teams=None, coach=None, state_file=None):
    if champions is None or teams is None:
        champions, teams = load_catalogs()
    draft = DraftStateMachine(champions, teams)
    coach = coach or CoachCopilot(champions, teams)
    state_path = Path(state_file) if state_file else None
    if state_path and state_path.exists():
        try:
            draft.restore(json.loads(state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as error:
            logger.warning("Ignoring unreadable series state %s: %s", state_path, error)

    lock = threading.Lock()
    app = FastAPI(title="Fearless Draft Organizer")

    def save(snapshot):
        if state_path is None:
            return
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = state_path.with_suffix(f"{state_path.suffix}.tmp")
            temp_path.write_text(json.dumps(snapshot), encoding="utf-8")
            temp_path.replace(state_path)
        except OSError as error:
            logger.warning("Could not persist series state %s: %s", state_path, error)

    def view():
        state = draft.snapshot()
        return {"state": state, "analysis": draft.analyze() if state else None}

    def run(command):
        with lock:
            try:
                command()
            except DraftStateError as error:
                raise HTTPException(status_code=400, detail=str(error))
            current = view()
            save(current["state"])
            return current

    def load_sample():
        draft.reset_series("C9", "T1", mode="hard", best_of=5)
        for champion_id in SAMPLE_GAME_ONE:
            draft.submit_action(champion_id)
        draft.advance_game(winner="blue")
        for champion_id in SAMPLE_GAME_TWO:
            draft.submit_action(champion_id)

    @app.get("/")
    def index():
        return FileResponse(INDEX_FILE)

    @app.get("/api/catalog")
    def catalog():
        return {"patch": DATA_DRAGON_VERSION, "champions": champions, "teams": teams}

    @app.get("/api/state")
    def state():
        with lock:
            return view()

    @app.post("/api/series/reset")
    def reset(request: ResetRequest):
        return run(
            lambda: draft.reset_series(request.blue_team_id, request.red_team_id, request.mode, request.best_of)
        )

    @app.post("/api/series/sample")
    def sample():
        return run(load_sample)

    @app.post("/api/series/action")
    def action(request: ActionRequest):
        return run(lambda: draft.submit_action(request.champion_id))

    @app.post("/api/series/undo")
    def undo():
        return run(draft.undo_last_action)

    @app.post("/api/series/swap")
    def swap():
        return run(draft.swap_sides)

    @app.post("/api/series/next-game")
    def next_game(request: AdvanceRequest):
        return run(lambda: draft.advance_game(request.winner))

    @app.post("/api/coach")
    def ask_coach():
        with lock:
            current = view()
        if current["state"] is None:
            raise HTTPException(status_code=400, detail="No active series")
        # Outside the lock, so a slow LLM never blocks the draft.
        return coach.brief(current["state"], current["analysis"])

    return app


if __name__ == "__main__":
    import uvicorn

    configured_state = os.environ.get("SERIES_STATE_FILE", str(DEFAULT_STATE_FILE))
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(create_app(state_file=configured_state or None), host=host, port=port)
