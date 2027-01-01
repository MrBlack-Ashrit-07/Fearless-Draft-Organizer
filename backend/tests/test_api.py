import pytest
from fastapi.testclient import TestClient

from backend import data_loader
from backend.coach_copilot import BRIEF_KEYS, CoachCopilot
from backend.main import create_app


@pytest.fixture
def catalogs():
    champions = data_loader._read_json(data_loader.CHAMPIONS_CACHE)["champions"]
    return champions, data_loader.load_teams(champions)


@pytest.fixture
def client(catalogs):
    champions, teams = catalogs
    coach = CoachCopilot(champions, teams, api_key="")
    with TestClient(create_app(champions, teams, coach)) as test_client:
        yield test_client


def test_page_and_catalog_are_served(client):
    assert "Load Sample Game 1" in client.get("/").text
    catalog = client.get("/api/catalog").json()
    assert catalog["patch"] == "16.24.1"
    assert len(catalog["teams"]) == 6
    assert client.get("/api/state").json() == {"state": None, "analysis": None}


def test_sample_lands_in_a_game_two_squeeze(client):
    body = client.post("/api/series/sample").json()
    state, analysis = body["state"], body["analysis"]

    assert (state["current_game_number"], state["step_index"]) == (2, 4)
    assert len(state["locked_blue"]) == 10
    assert state["next_turn"] == {"side": "blue", "action": "ban", "slot": 3}
    assert analysis["ban_recommendations"][0]["champion_id"] in ("Anivia", "Cassiopeia")
    assert "Drops Faker to 1" in analysis["ban_recommendations"][0]["reason"]


def test_action_undo_and_swap(client):
    client.post("/api/series/reset", json={"blue_team_id": "C9", "red_team_id": "T1"})
    assert client.post("/api/series/action", json={"champion_id": "Azir"}).json()["state"]["step_index"] == 1
    assert client.post("/api/series/undo").json()["state"]["step_index"] == 0

    rejected = client.post("/api/series/swap")
    assert rejected.status_code == 400
    assert "upcoming game" in rejected.json()["detail"]

    client.post("/api/series/sample")
    for _ in range(4):
        client.post("/api/series/undo")
    assert client.post("/api/series/swap").json()["state"]["blue_team_id"] == "T1"


def test_coach_brief(client):
    assert client.post("/api/coach").status_code == 400
    client.post("/api/series/sample")

    brief = client.post("/api/coach").json()

    assert brief["source"] == "fallback"
    assert set(brief) == {*BRIEF_KEYS, "source"}


def test_series_persists_across_restarts_and_records_winner(tmp_path, catalogs):
    champions, teams = catalogs
    coach = CoachCopilot(champions, teams, api_key="")
    state_file = tmp_path / "series_state.json"

    with TestClient(create_app(champions, teams, coach, state_file=state_file)) as first:
        sample = first.post("/api/series/sample").json()["state"]
        locked = set(sample["locked_blue"])
        taken = set(sample["unavailable_now"])
        remaining = [cid for cid in sorted(champions) if cid not in locked and cid not in taken][:16]
        for cid in remaining:
            first.post("/api/series/action", json={"champion_id": cid})
        advanced = first.post("/api/series/next-game", json={"winner": "red"}).json()["state"]
        assert advanced["current_game_number"] == 3
        assert advanced["games"][1]["winner"] == "red"

    with TestClient(create_app(champions, teams, coach, state_file=state_file)) as restarted:
        restored = restarted.get("/api/state").json()
        assert restored["state"] == advanced
        assert restored["analysis"] is not None

    state_file.write_text("{corrupt", encoding="utf-8")
    with TestClient(create_app(champions, teams, coach, state_file=state_file)) as recovered:
        assert recovered.get("/api/state").json() == {"state": None, "analysis": None}
