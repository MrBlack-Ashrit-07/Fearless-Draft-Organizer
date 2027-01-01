import json
import threading
from types import SimpleNamespace

import pytest

from backend import coach_copilot, data_loader
from backend.coach_copilot import BRIEF_KEYS, CoachCopilot
from backend.draft_state import DRAFT_SEQUENCE, DraftStateMachine


class FakeClient:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **request):
        self.requests.append(request)
        reply = self.reply(request) if callable(self.reply) else self.reply
        if isinstance(reply, Exception):
            raise reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.fixture(scope="module")
def catalogs():
    champions = data_loader._read_json(data_loader.CHAMPIONS_CACHE)["champions"]
    return champions, data_loader.load_teams(champions)


@pytest.fixture
def draft(catalogs):
    machine = DraftStateMachine(*catalogs)
    machine.reset_series("C9", "T1", "hard", 3)
    return machine


def context_of(request):
    return json.loads(request["messages"][1]["content"])


def good_reply(request):
    champion_id = context_of(request)["candidates"][0]["champion_id"]
    return {
        "headline": "Pinch their pool now.",
        "top_recommendation": f"Take {champion_id} right away.",
        "flex_or_risk_warning": "Watch the next rotation.",
        "macro_angle": "Keep dragon control in mind.",
    }


def ask(coach, draft):
    return coach.brief(draft.snapshot(), draft.analyze())


def fill(draft, steps):
    """Submit the first legal champion for each of the next turns."""
    for _ in range(steps):
        state = draft.snapshot()
        side = state["next_turn"]["side"]
        blocked = set(state["unavailable_now"]) | set(state[f"locked_{side}"])
        draft.submit_action(next(item for item in sorted(draft._champions) if item not in blocked))


@pytest.mark.parametrize("value", [None, "", "   "])
def test_without_a_key_the_fallback_is_used(monkeypatch, tmp_path, catalogs, draft, value):
    monkeypatch.setattr(coach_copilot, "ENV_FILE", tmp_path / ".env")
    if value is None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GROQ_API_KEY", value)

    brief = ask(CoachCopilot(*catalogs), draft)

    top = draft.analyze()["ban_recommendations"][0]
    assert brief["source"] == "fallback"
    assert set(brief) == {*BRIEF_KEYS, "source"}
    assert top["champion_id"] in brief["top_recommendation"]
    assert "T1" in brief["macro_angle"]


@pytest.mark.parametrize("from_file", [False, True])
def test_client_is_built_from_the_environment_or_env_file(monkeypatch, tmp_path, catalogs, from_file):
    env_file = tmp_path / ".env"
    monkeypatch.setattr(coach_copilot, "ENV_FILE", env_file)
    if from_file:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        env_file.write_text("GROQ_API_KEY=test-key\n", encoding="utf-8")
    else:
        monkeypatch.setenv("GROQ_API_KEY", "test-key")

    client = CoachCopilot(*catalogs)._client

    assert client.api_key == "test-key"
    assert client.max_retries == 0
    assert client.timeout == 4.0


def test_llm_brief_is_returned_from_a_small_context(catalogs, draft):
    client = FakeClient(good_reply)

    brief = ask(CoachCopilot(*catalogs, client=client), draft)

    assert brief["source"] == "llm"
    request = client.requests[0]
    assert request["response_format"] == {"type": "json_object"}
    context = context_of(request)
    assert context["current_turn"] == {"side": "blue", "action": "ban", "slot": 1}
    assert len(context["candidates"]) == 3
    assert "roster" not in request["messages"][1]["content"]
    assert len(request["messages"][1]["content"]) < 3000


def test_opening_prompt_does_not_invent_a_squeeze(catalogs, draft):
    client = FakeClient(good_reply)

    ask(CoachCopilot(*catalogs, client=client), draft)

    assert context_of(client.requests[0])["enemy_squeeze_alerts"] == []
    assert "priority power picks" in client.requests[0]["messages"][0]["content"]


def test_pick_turns_get_legal_pick_candidates(catalogs, draft):
    fill(draft, 6)
    client = FakeClient(good_reply)

    brief = ask(CoachCopilot(*catalogs, client=client), draft)

    candidates = context_of(client.requests[0])["candidates"]
    assert brief["source"] == "llm"
    assert len(candidates) == 3
    assert not {item["champion_id"] for item in candidates} & set(draft.snapshot()["unavailable_now"])


@pytest.mark.parametrize(
    "reply",
    [
        RuntimeError("429 rate limit"),
        TimeoutError(),
        "not json",
        None,
        [],
        {"headline": "Only one key"},
        {key: "" for key in BRIEF_KEYS},
    ],
)
def test_api_and_format_failures_fall_back(catalogs, draft, reply):
    brief = ask(CoachCopilot(*catalogs, client=FakeClient(reply)), draft)

    assert brief["source"] == "fallback"
    assert all(brief[key] for key in BRIEF_KEYS)


@pytest.mark.parametrize(
    "field, text",
    [
        ("top_recommendation", "Ban Aatrox."),
        ("top_recommendation", "Ban whatever they like."),
        ("headline", "Ban Wukong now."),
        ("headline", "one two three four five six seven eight nine"),
        ("macro_angle", "Their aatrox wins dragons."),
    ],
)
def test_guardrail_rejects_champions_that_cannot_be_used(catalogs, draft, field, text):
    draft.submit_action("Aatrox")
    draft.submit_action("MonkeyKing")

    def reply(request):
        return {**good_reply(request), field: text}

    assert ask(CoachCopilot(*catalogs, client=FakeClient(reply)), draft)["source"] == "fallback"


def test_guardrail_rejects_a_fearless_locked_champion(catalogs, draft):
    fill(draft, len(DRAFT_SEQUENCE))
    locked = draft.snapshot()["games"][0]["blue_picks"][0]
    draft.advance_game()

    def reply(request):
        return {**good_reply(request), "top_recommendation": f"Ban {locked}."}

    assert ask(CoachCopilot(*catalogs, client=FakeClient(reply)), draft)["source"] == "fallback"


def test_slow_api_is_cut_off(catalogs, draft):
    release = threading.Event()

    def stall(request):
        release.wait(5)
        return good_reply(request)

    coach = CoachCopilot(*catalogs, client=FakeClient(stall), timeout=0.05)
    try:
        assert ask(coach, draft)["source"] == "fallback"
    finally:
        release.set()


def test_cache_serves_the_same_state_after_undo(catalogs, draft):
    client = FakeClient(good_reply)
    coach = CoachCopilot(*catalogs, client=client)

    draft.submit_action("Aatrox")
    first = ask(coach, draft)
    draft.undo_last_action()
    draft.submit_action("Aatrox")

    assert ask(coach, draft) == first
    assert len(client.requests) == 1

    draft.undo_last_action()
    draft.submit_action("Ahri")
    ask(coach, draft)
    assert len(client.requests) == 2


def test_fallbacks_are_not_cached(catalogs, draft):
    replies = [RuntimeError("down")]
    coach = CoachCopilot(*catalogs, client=FakeClient(lambda request: replies.pop() if replies else good_reply(request)))

    assert ask(coach, draft)["source"] == "fallback"
    assert ask(coach, draft)["source"] == "llm"


def test_completed_draft_asks_for_a_summary(catalogs, draft):
    fill(draft, len(DRAFT_SEQUENCE))
    picked = draft.snapshot()["games"][0]["blue_picks"][0]
    client = FakeClient(
        {
            "headline": "Play for early dragons.",
            "top_recommendation": f"Path around {picked} early.",
            "flex_or_risk_warning": "Watch the lane assignments.",
            "macro_angle": "Both teams value dragons.",
        }
    )

    brief = ask(CoachCopilot(*catalogs, client=client), draft)
    fallback = ask(CoachCopilot(*catalogs, api_key=""), draft)

    assert brief["source"] == "llm"
    assert "Summarize both comps" in client.requests[0]["messages"][0]["content"]
    assert set(context_of(client.requests[0])["comps"]) == {"blue", "red"}
    assert fallback["source"] == "fallback"
    assert set(fallback) == {*BRIEF_KEYS, "source"}
    assert picked in fallback["top_recommendation"]


def test_fallback_handles_exhausted_pools(catalogs, draft):
    champions, teams = catalogs
    emptied = {
        team_id: {**team, "roster": {role: {**player, "pool": []} for role, player in team["roster"].items()}}
        for team_id, team in teams.items()
    }
    machine = DraftStateMachine(champions, emptied)
    machine.reset_series("C9", "T1", "hard", 3)
    coach = CoachCopilot(champions, emptied, api_key="")

    assert ask(coach, machine)["headline"] == "No comfort targets left to ban."
    fill(machine, 6)
    assert "Pool Exhausted" in ask(coach, machine)["top_recommendation"]


def test_rate_limit_fails_over_to_backup_model_and_skips_cooled_model(catalogs, draft):
    def responder(request):
        if request["model"] == "openai/gpt-oss-20b":
            raise RuntimeError("429 rate_limit_exceeded")
        return good_reply(request)

    client = FakeClient(responder)
    coach = CoachCopilot(*catalogs, client=client)

    first = ask(coach, draft)
    assert first["source"] == "llm"
    assert [req["model"] for req in client.requests] == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]

    draft.submit_action("Aatrox")
    second = ask(coach, draft)
    assert second["source"] == "llm"
    assert client.requests[-1]["model"] == "openai/gpt-oss-120b"


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("flex_or_risk_warning", "Cloud9's Sylas flex in Mid or Jungle is dangerous."),
        ("macro_angle", "Gen.G prefers early dragon setups."),
        ("flex_or_risk_warning", "Watch out for Chovy roaming first."),
        ("top_recommendation", "Ban Jayce to deny Cloud9's Doran."),
        ("flex_or_risk_warning", "Doran (C9) can punish top."),
        ("top_recommendation", "Ban Anivia to deny Doran's comfort pick."),
        ("flex_or_risk_warning", "Faker is already squeezed with 0 comfort picks."),
        ("top_recommendation", "Acting_team should ban Jayce right away."),
    ],
)
def test_guardrail_rejects_entity_and_claim_hallucinations(catalogs, draft, field, text):
    def reply(request):
        return {**good_reply(request), field: text}

    assert ask(CoachCopilot(*catalogs, client=FakeClient(reply)), draft)["source"] == "fallback"


def test_guardrail_allows_accurate_player_and_english_word_mentions(catalogs, draft):
    def reply(request):
        return {
            "headline": "Ban Jayce right now.",
            "top_recommendation": "Ban Jayce to deny Doran on T1.",
            "flex_or_risk_warning": "Tactical vision on river keeps Thanatos safe.",
            "macro_angle": "Focus on early dragon setup against T1.",
        }

    assert ask(CoachCopilot(*catalogs, client=FakeClient(reply)), draft)["source"] == "llm"
