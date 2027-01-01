import io
import json
from urllib.error import URLError

import pytest

from backend import data_loader
from backend.analytics import ROLES
from backend.draft_state import DraftStateMachine


def offline(url, timeout):
    raise URLError("offline")


def respond(body):
    return lambda url, timeout: io.BytesIO(body.encode("utf-8"))


@pytest.fixture
def catalogs(monkeypatch):
    monkeypatch.setattr(data_loader, "urlopen", offline)
    return data_loader.load_catalogs()


def test_live_data_dragon_is_pinned_and_keeps_cached_roles(monkeypatch):
    requested = []

    def fake_urlopen(url, timeout):
        requested.append(url)
        return respond(json.dumps({"data": {"Aatrox": {"name": "Live Aatrox"}, "Newcomer": {"name": "New"}}}))(url, timeout)

    monkeypatch.setattr(data_loader, "urlopen", fake_urlopen)

    champions = data_loader.load_champions()

    assert requested == ["https://ddragon.leagueoflegends.com/cdn/16.24.1/data/en_US/champion.json"]
    assert champions["Aatrox"]["name"] == "Live Aatrox"
    assert champions["Aatrox"]["roles"] == ["Top", "Jungle"]
    assert champions["Newcomer"]["roles"] == []


@pytest.mark.parametrize("urlopen", [offline, respond("not json"), respond("{}"), respond('{"data": {}}')])
def test_falls_back_to_the_snapshot(monkeypatch, urlopen):
    monkeypatch.setattr(data_loader, "urlopen", urlopen)

    champions = data_loader.load_champions()

    assert len(champions) == 173
    assert champions["MonkeyKing"]["name"] == "Wukong"


def test_snapshot_champions_are_complete(catalogs):
    champions, _ = catalogs

    for champion_id, champion in champions.items():
        assert champion["id"] == champion_id
        assert champion["roles"] and set(champion["roles"]) <= set(ROLES)
        assert champion["icon_url"].endswith(f"/16.24.1/img/champion/{champion_id}.png")


def test_cached_teams_match_the_architecture(catalogs):
    _, teams = catalogs

    assert set(teams) == {"C9", "T1", "GEN", "G2", "BLG", "TL"}
    for team_id, team in teams.items():
        assert team["team_id"] == team_id
        assert set(team["macro_profile"]) == {"early_objective_bias", "avg_game_time_min", "notes"}
        for player in team["roster"].values():
            ids = [entry["champion_id"] for entry in player["pool"]]
            assert len(ids) == len(set(ids)) == 6
            for entry in player["pool"]:
                assert 0 <= entry["win_rate"] <= 1
                assert entry["is_comfort"] == (entry["games"] >= 3 or entry["win_rate"] >= 0.55)


def test_unknown_champion_in_a_pool_is_rejected(catalogs):
    champions, _ = catalogs
    del champions["Azir"]

    with pytest.raises(ValueError, match="Azir"):
        data_loader.load_teams(champions)


def test_loaded_catalogs_drive_a_draft_with_analytics(catalogs):
    machine = DraftStateMachine(*catalogs)
    machine.reset_series("T1", "GEN", "hard", 5)

    analysis = machine.analyze()

    assert set(analysis["squeeze_alerts"]) == {"T1", "GEN"}
    assert len(analysis["ban_recommendations"]) == 3
