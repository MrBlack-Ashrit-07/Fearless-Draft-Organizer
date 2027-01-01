import json
import logging
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen

from .analytics import ROLES


DATA_DRAGON_VERSION = "16.24.1"
DATA_DRAGON_URL = "https://ddragon.leagueoflegends.com/cdn"
DATA_DIR = Path(__file__).parent / "data"
CHAMPIONS_CACHE = DATA_DIR / "champions_cache.json"
TEAMS_CACHE = DATA_DIR / "teams_cache.json"

logger = logging.getLogger(__name__)


def load_champions(timeout=5):
    """Return the champion catalog from Data Dragon, or the local snapshot if that fails.

    Data Dragon has no lane roles, so those always come from the snapshot.
    """
    cached = _read_json(CHAMPIONS_CACHE)["champions"]
    url = f"{DATA_DRAGON_URL}/{DATA_DRAGON_VERSION}/data/en_US/champion.json"
    try:
        with urlopen(url, timeout=timeout) as response:
            data = json.load(response)["data"]
        champions = {
            champion_id: {
                "id": champion_id,
                "name": item["name"],
                "roles": cached.get(champion_id, {}).get("roles", []),
                "icon_url": f"{DATA_DRAGON_URL}/{DATA_DRAGON_VERSION}/img/champion/{champion_id}.png",
            }
            for champion_id, item in data.items()
        }
        if not champions:
            raise ValueError("Data Dragon returned no champions")
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning("Data Dragon unavailable, using %s: %s", CHAMPIONS_CACHE.name, error)
        return cached
    return champions


def load_teams(champions):
    """Return the cached teams keyed by ID, checked against the champion catalog."""
    teams = _read_json(TEAMS_CACHE)["teams"]
    for team_id, team in teams.items():
        if set(team["roster"]) != set(ROLES):
            raise ValueError(f"{team_id} roster must have exactly these roles: {', '.join(ROLES)}")
        for player in team["roster"].values():
            unknown = [entry["champion_id"] for entry in player["pool"] if entry["champion_id"] not in champions]
            if unknown:
                raise ValueError(f"{team_id} {player['player_name']} has unknown champions: {', '.join(unknown)}")
    return teams


def load_catalogs(timeout=5):
    champions = load_champions(timeout)
    return champions, load_teams(champions)


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
