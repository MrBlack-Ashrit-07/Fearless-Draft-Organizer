import json
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from draft_state import SeriesState

app = FastAPI(title="Fearless Draft Organizer API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DATA_PATH = Path(__file__).parent / "data" / "teams_cache.json"
TEAMS_DATA = json.loads(DATA_PATH.read_text())["teams"]

# In-memory active session (MVP)
active_series = SeriesState(blue_team="Cloud9", red_team="T1", mode="hard")

class CreateSeriesRequest(BaseModel):
    blue_team: str = "Cloud9"
    red_team: str = "T1"
    mode: str = "hard"

class ActionRequest(BaseModel):
    champion: str

@app.get("/api/teams")
def list_teams():
    return TEAMS_DATA

@app.post("/api/series/reset")
def reset_series(req: CreateSeriesRequest):
    global active_series
    if req.blue_team not in TEAMS_DATA or req.red_team not in TEAMS_DATA:
        raise HTTPException(status_code=400, detail="Unknown team name.")
    active_series = SeriesState(req.blue_team, req.red_team, req.mode)
    return get_state()

@app.get("/api/series/state")
def get_state():
    state = active_series.to_dict()
    state["squeeze_alerts"] = {
        "blue": active_series.calculate_pool_squeeze(TEAMS_DATA[active_series.blue_team], "blue"),
        "red": active_series.calculate_pool_squeeze(TEAMS_DATA[active_series.red_team], "red"),
    }
    return state

@app.post("/api/series/action")
def draft_action(req: ActionRequest):
    try:
        active_series.make_action(req.champion)
        return get_state()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/series/next-game")
def next_game():
    try:
        active_series.advance_game()
        return get_state()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))