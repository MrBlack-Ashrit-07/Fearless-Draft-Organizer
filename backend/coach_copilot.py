"""Turn the deterministic draft analytics into coach talking points.

The LLM only rewords a small, pre-filtered context packet. Anything it returns is
checked, and every failure falls back to a brief built without it.
"""

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import unicodedata
from pathlib import Path

from .analytics import POOL_EXHAUSTED_MESSAGE, SIDES


DEFAULT_MODEL = "openai/gpt-oss-20b"
FALLBACK_MODELS = ("openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b")
TIMEOUT_SECONDS = 4.0
MAX_OUTPUT_TOKENS = 450
RATE_LIMIT_COOLDOWN_SECONDS = 15.0
ENV_FILE = Path(__file__).parent / ".env"
BRIEF_KEYS = ("headline", "top_recommendation", "flex_or_risk_warning", "macro_angle")
MAX_HEADLINE_WORDS = 8
AMBIGUOUS_HANDLES = frozenset({"on", "tactical"})

SYSTEM_PROMPT = """You are a League of Legends draft coach working under a live timer.
Use only the facts in the JSON context. Never invent champions, players, teams or statistics.
Reply with one JSON object with exactly these four string keys:
- "headline": a punchy callout of at most 8 words.
- "top_recommendation": one actionable sentence.
- "flex_or_risk_warning": one sentence about an ambiguous flex pick, an opponent risk or a squeezed role.
- "macro_angle": one sentence tying the draft to the macro profile."""

TURN_PROMPT = """Task: advise {acting_team} against {enemy_team} on the current turn. Focus: {focus}.
Frame every sentence for {acting_team} (countering {enemy_team}, never helping {enemy_team}).
Each candidate's player belongs to its "player_team" — never attribute a player to the other team.
"top_recommendation" must cite one champion from "candidates", spelled as its champion_id or champion_name, and name no other champion.
Never write raw JSON key names such as champion_id, champion_name, acting_team, enemy_team, or player_team in your reply.
"headline" may name only champions from "candidates".
In other fields, name only champions in "candidates", "current_picks", or "enemy_squeeze_alerts". If a team's list in "current_picks" is empty, do not claim it picked a champion.
If "remaining_after_ban" is 1, say banning it drops that player to 1 comfort pick (not 0 or their last pick).
If "candidates" is empty, name no champion and say the comfort pool is exhausted."""

SUMMARY_PROMPT = """Task: the draft is complete. Summarize both comps and give 1 early-game macro gameplan.
"top_recommendation" is the gameplan and must say which team it is for.
"flex_or_risk_warning" summarizes in one sentence what each team's comp does, naming both teams.
Name only champions listed in "comps"."""

SQUEEZE_FOCUS = "exploit or protect the squeezed comfort pools"
OPENING_FOCUS = "priority power picks and denying enemy macro comfort; there is no squeeze yet, so do not claim one"

logger = logging.getLogger(__name__)


def _create_client(api_key, timeout):
    if api_key is None:
        api_key = os.environ.get("GROQ_API_KEY")
        if api_key is None:
            try:
                from dotenv import dotenv_values
            except ImportError:
                return None
            api_key = dotenv_values(ENV_FILE).get("GROQ_API_KEY")
    if not api_key or not api_key.strip():
        return None
    try:
        from groq import Groq

        # Retries would multiply the latency budget, so failures go straight to the fallback.
        return Groq(api_key=api_key.strip(), timeout=timeout, max_retries=0)
    except Exception as error:
        logger.warning("Groq client unavailable: %s", error)
        return None


def _normalize(text):
    return unicodedata.normalize("NFKC", text).replace("\u2019", "'").replace("\u2011", "-")


def _is_rate_limit(error):
    if getattr(error, "status_code", None) == 429 or type(error).__name__ == "RateLimitError":
        return True
    message = str(error).lower()
    return "429" in message or "rate limit" in message or "rate_limit" in message


class CoachCopilot:
    """Produce the four-field coach brief, on demand only."""

    def __init__(self, champions, teams, api_key=None, client=None, model=None, timeout=TIMEOUT_SECONDS):
        self._champions = champions
        self._teams = teams
        self._client = client if client is not None else _create_client(api_key, timeout)
        configured = model or os.environ.get("GROQ_MODEL")
        self._model = configured or DEFAULT_MODEL
        self._models = (configured,) if configured else FALLBACK_MODELS
        self._cooldowns = {}
        self._timeout = timeout
        self._cache = {}
        self._mention_patterns = self._build_mention_patterns(champions)
        self._team_patterns, self._player_patterns = self._build_entity_patterns(teams)

    def brief(self, state, analysis):
        """Return the brief for a state snapshot and its analysis, tagged with its source."""
        key = self._state_key(state)
        if key in self._cache:
            return dict(self._cache[key])

        context = self._build_context(state, analysis)
        if self._client is not None:
            try:
                brief = self._request_brief(context, state)
            except queue.Empty:
                logger.warning("Coach fallback: Groq exceeded %ss", self._timeout)
            except Exception as error:
                logger.warning("Coach fallback: %s: %s", type(error).__name__, error)
            else:
                brief["source"] = "llm"
                self._cache[key] = brief
                return dict(brief)

        # Fallbacks are not cached, so a later click can still reach the LLM.
        return {**self._fallback(context), "source": "fallback"}

    def _ordered_models(self):
        now = time.monotonic()
        ready = [model for model in self._models if self._cooldowns.get(model, 0.0) <= now]
        cooled = [model for model in self._models if self._cooldowns.get(model, 0.0) > now]
        return ready + cooled

    def _request_brief(self, context, state):
        deadline = time.monotonic() + self._timeout
        models = self._ordered_models()
        last_error = None
        for index, model in enumerate(models):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            try:
                brief = self._parse(self._complete(context, model, remaining))
                self._check(brief, context, state)
                return brief
            except Exception as error:
                last_error = error
                if _is_rate_limit(error) and index < len(models) - 1:
                    self._cooldowns[model] = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS
                    logger.info("Coach rate limit on %s; failing over to %s", model, models[index + 1])
                    continue
                raise
        raise last_error

    @staticmethod
    def _state_key(state):
        # Every pick and ban is included: after an undo, a different champion gives
        # the same game number and step index but needs a different brief.
        relevant = [
            state["mode"],
            state["current_game_number"],
            state["step_index"],
            state["blue_team_id"],
            state["red_team_id"],
            state["games"],
        ]
        return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode("utf-8")).hexdigest()

    def _build_context(self, state, analysis):
        turn = state["next_turn"]
        context = {
            "game_number": state["current_game_number"],
            "mode": state["mode"],
            "current_turn": turn,
            "flex_warnings": [
                {
                    "team": self._teams[item["team_id"]]["name"],
                    "champion_id": item["champion_id"],
                    "possible_roles": item["possible_roles"],
                }
                for item in analysis["flex_warnings"]
                if len(item["possible_roles"]) >= 2
            ],
        }

        if turn is None:
            game = state["games"][-1]
            context["comps"] = {
                side: {
                    "team": self._teams[state[f"{side}_team_id"]]["name"],
                    "champion_ids": list(game[f"{side}_picks"]),
                    "macro_profile": self._macro(state[f"{side}_team_id"]),
                }
                for side in SIDES
            }
            return context

        game = state["games"][-1]
        acting_side = turn["side"]
        enemy_side = "red" if acting_side == "blue" else "blue"
        acting_id = state[f"{acting_side}_team_id"]
        enemy_id = state[f"{enemy_side}_team_id"]
        recommendations = analysis[f"{turn['action']}_recommendations"]
        acting_name = self._teams[acting_id]["name"]
        enemy_name = self._teams[enemy_id]["name"]
        context["acting_team"] = acting_name
        context["enemy_team"] = enemy_name
        context["current_picks"] = {
            acting_name: list(game[f"{acting_side}_picks"]),
            enemy_name: list(game[f"{enemy_side}_picks"]),
        }
        context["candidates"] = [
            {
                "champion_name": self._champions[item["champion_id"]].get("name", item["champion_id"]),
                "player_team": self._teams[item["team_id"]]["name"],
                **{key: item[key] for key in ("champion_id", "player_name", "role", "reason")},
                **(
                    {"remaining_after_ban": item["remaining_after_ban"]}
                    if "remaining_after_ban" in item
                    else {}
                ),
            }
            for item in recommendations
        ]
        context["enemy_squeeze_alerts"] = [
            {
                key: item[key]
                for key in ("role", "player_name", "status", "remaining_count", "remaining_champions", "message")
            }
            for item in analysis["squeeze_alerts"][enemy_id]
            if item["status"] != "safe"
        ]
        context["acting_macro_profile"] = self._macro(acting_id)
        context["enemy_macro_profile"] = self._macro(enemy_id)
        return context

    def _macro(self, team_id):
        profile = self._teams[team_id]["macro_profile"]
        return {"early_objective_bias": profile["early_objective_bias"], "notes": profile["notes"]}

    def _complete(self, context, model=None, timeout=None):
        chosen_model = model or self._model
        budget = self._timeout if timeout is None else timeout
        if context["current_turn"] is None:
            task = SUMMARY_PROMPT
        else:
            task = TURN_PROMPT.format(
                acting_team=context["acting_team"],
                enemy_team=context["enemy_team"],
                focus=SQUEEZE_FOCUS if context["enemy_squeeze_alerts"] else OPENING_FOCUS,
            )
        request = {
            "model": chosen_model,
            "messages": [
                {"role": "system", "content": f"{SYSTEM_PROMPT}\n\n{task}"},
                {"role": "user", "content": json.dumps(context)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.3,
            "max_tokens": MAX_OUTPUT_TOKENS,
        }
        if chosen_model.startswith("openai/gpt-oss"):
            request["extra_body"] = {"reasoning_effort": "low"}

        # The client timeout applies per network operation, so the wall-clock limit is enforced here.
        result = queue.Queue(maxsize=1)

        def run():
            try:
                result.put((self._client.chat.completions.create(**request), None))
            except Exception as error:
                result.put((None, error))

        threading.Thread(target=run, daemon=True).start()
        response, error = result.get(timeout=budget)
        if error is not None:
            raise error
        return response.choices[0].message.content

    @staticmethod
    def _parse(content):
        brief = json.loads(content)
        if not isinstance(brief, dict) or set(brief) != set(BRIEF_KEYS):
            raise ValueError("response does not have exactly the four brief keys")
        if not all(isinstance(value, str) and value.strip() for value in brief.values()):
            raise ValueError("brief values must be non-empty strings")
        if len(brief["headline"].split()) > MAX_HEADLINE_WORDS:
            raise ValueError("headline is too long")
        return {key: brief[key].replace("\u2011", "-").strip() for key in BRIEF_KEYS}

    @staticmethod
    def _build_mention_patterns(champions):
        patterns = {}
        for champion_id, champion in champions.items():
            name = _normalize(champion.get("name", champion_id))
            spellings = {champion_id, name, name.replace("'", ""), name.split(" & ")[0]}
            spellings.update({"Renata Glasc": ["Renata"], "Dr. Mundo": ["Mundo"], "Jarvan IV": ["Jarvan"]}.get(name, []))
            alternatives = "|".join(re.escape(item) for item in sorted(spellings, key=len, reverse=True))
            patterns[champion_id] = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)
        return patterns

    @staticmethod
    def _build_entity_patterns(teams):
        team_patterns = {}
        player_patterns = {}
        for team_id, team in teams.items():
            name = _normalize(team.get("name", team_id))
            # Match full team name case-insensitively and short team_id case-sensitively.
            team_patterns[team_id] = re.compile(
                rf"(?<!\w)(?:(?i:{re.escape(name)})|{re.escape(team_id)})(?!\w)"
            )
            players = {}
            for player in team.get("roster", {}).values():
                pname = _normalize(player["player_name"])
                flags = 0 if pname.lower() in AMBIGUOUS_HANDLES else re.IGNORECASE
                players[pname] = re.compile(rf"(?<!\w){re.escape(pname)}(?!\w)", flags)
            player_patterns[team_id] = players
        return team_patterns, player_patterns

    def _mentions(self, text):
        text = _normalize(text)
        return {champion_id for champion_id, pattern in self._mention_patterns.items() if pattern.search(text)}

    def _check(self, brief, context, state):
        """Reject briefs that hallucinate champions, teams, player ownership, or fake squeezes."""
        turn = context["current_turn"]
        full_text = _normalize(" ".join(brief.values()))
        if turn is None:
            picked = {champion_id for comp in context["comps"].values() for champion_id in comp["champion_ids"]}
            invalid = self._mentions(full_text) - picked
        else:
            candidates = {item["champion_id"] for item in context["candidates"]}
            locked = set(state[f"locked_{turn['side']}"])
            game = state["games"][-1]
            banned = set(game["blue_bans"]) | set(game["red_bans"])
            current_picks = set(game["blue_picks"]) | set(game["red_picks"])
            squeezed = {
                champion_id
                for item in context["enemy_squeeze_alerts"]
                for champion_id in item.get("remaining_champions", [])
            }
            recommended = self._mentions(brief["top_recommendation"])
            if candidates and not recommended:
                raise ValueError("top_recommendation cites no candidate")
            invalid = (recommended | self._mentions(brief["headline"])) - candidates
            allowed_context = (candidates | current_picks | squeezed) - (locked | banned)
            invalid |= self._mentions(f"{brief['flex_or_risk_warning']} {brief['macro_angle']}") - allowed_context
        if invalid:
            raise ValueError(f"brief names champions that are not allowed: {', '.join(sorted(invalid))}")

        self._check_entities_and_claims(brief, context, state, full_text)

    def _check_entities_and_claims(self, brief, context, state, full_text):
        if re.search(
            r"\b(?:acting_team|enemy_team|champion_id|champion_name|player_team|remaining_after_ban|current_picks|enemy_squeeze_alerts)\b",
            full_text,
            re.IGNORECASE,
        ):
            raise ValueError("brief leaked raw JSON field names")

        active_ids = (state["blue_team_id"], state["red_team_id"])
        for team_id, pattern in self._team_patterns.items():
            if team_id not in active_ids and pattern.search(full_text):
                raise ValueError(f"brief names team outside the series: {team_id}")
            if team_id not in active_ids:
                for pname, player_pattern in self._player_patterns[team_id].items():
                    if pname.lower() not in AMBIGUOUS_HANDLES and player_pattern.search(full_text):
                        raise ValueError(f"brief names player outside the series: {pname}")

        # Reject cross-team player attribution (e.g. "Cloud9's Doran", "C9 Doran", "Doran (C9)").
        role_words = r"(?:(?:top|jungle|jungler|mid|adc|bot|support|laner|player)\s+){0,2}"
        for own_id, other_id in (active_ids, active_ids[::-1]):
            team_name = _normalize(self._teams[own_id].get("name", own_id))
            team_token = rf"(?:(?i:{re.escape(team_name)})|{re.escape(own_id)})"
            for pname in self._player_patterns[other_id]:
                player_token = re.escape(pname) if pname.lower() in AMBIGUOUS_HANDLES else rf"(?i:{re.escape(pname)})"
                misattributed = re.compile(
                    rf"(?<!\w)(?:{team_token}(?:'s)?\s+{role_words}{player_token}"
                    rf"|{player_token}\s*(?:\(\s*{team_token}\s*\)|of\s+{team_token}))(?!\w)"
                )
                if misattributed.search(full_text):
                    raise ValueError(f"brief attributes {pname} to {own_id}")

        turn = context["current_turn"]
        if turn is None:
            return

        # If top_recommendation names a player on the target team, that player must play the recommended champion.
        recommended = self._mentions(brief["top_recommendation"])
        if recommended and context["candidates"]:
            target_side = ("red" if turn["side"] == "blue" else "blue") if turn["action"] == "ban" else turn["side"]
            target_team_id = state[f"{target_side}_team_id"]
            rec_text = _normalize(brief["top_recommendation"])
            valid_owners = {
                _normalize(player["player_name"])
                for player in self._teams[target_team_id].get("roster", {}).values()
                if any(entry["champion_id"] in recommended and entry["is_comfort"] for entry in player.get("pool", []))
            }
            mentioned_teammates = {
                pname
                for pname, pattern in self._player_patterns[target_team_id].items()
                if pname.lower() not in AMBIGUOUS_HANDLES and pattern.search(rec_text)
            }
            if mentioned_teammates and not (mentioned_teammates & valid_owners):
                raise ValueError(
                    f"top_recommendation attributes {', '.join(sorted(mentioned_teammates))} to {', '.join(sorted(recommended))}"
                )

        # Prevent inventing a pool-exhaustion/squeeze crisis when no enemy squeeze exists or is created.
        creates_squeeze = any(item.get("remaining_after_ban", 99) <= 1 for item in context["candidates"])
        if not context["enemy_squeeze_alerts"] and not creates_squeeze:
            if re.search(
                r"\b(?:pool\s+exhausted|0\s+comfort|no\s+comfort\s+picks?\s+(?:left|remaining)|squeezed)\b",
                full_text,
                re.IGNORECASE,
            ):
                raise ValueError("brief invents a comfort squeeze when none exists")

    def _fallback(self, context):
        if context["current_turn"] is None:
            return self._summary_fallback(context)

        action = context["current_turn"]["action"]
        enemy = context["enemy_team"]
        if context["candidates"]:
            target = context["candidates"][0]
            name = self._champions[target["champion_id"]].get("name", target["champion_id"])
            headline = f"Ban {name} now." if action == "ban" else f"Lock in {name}."
            recommendation = f"{action.title()} {target['champion_id']}: {target['reason']}."
        elif action == "ban":
            headline = "No comfort targets left to ban."
            recommendation = f"{enemy} has no comfort pick left to target, so ban for your own game plan."
        else:
            headline = "Comfort pool exhausted."
            recommendation = f"{POOL_EXHAUSTED_MESSAGE}: draft for team composition."

        if context["flex_warnings"]:
            warning = self._flex_sentence(context["flex_warnings"][0])
        elif context["enemy_squeeze_alerts"]:
            alert = context["enemy_squeeze_alerts"][0]
            warning = f"{enemy} {alert['role']} is squeezed: {alert['message']}."
        else:
            warning = "No enemy role is squeezed yet and no flex pick is ambiguous."

        macro = context["enemy_macro_profile"]
        return {
            "headline": headline,
            "top_recommendation": recommendation,
            "flex_or_risk_warning": warning,
            "macro_angle": f"Draft against {enemy}'s {macro['early_objective_bias']}: {macro['notes']}",
        }

    def _summary_fallback(self, context):
        blue, red = (context["comps"][side] for side in SIDES)
        comps = " faces ".join(
            f"{comp['team']} ({', '.join(comp['champion_ids'])})" for comp in (blue, red)
        )
        if context["flex_warnings"]:
            warning = self._flex_sentence(context["flex_warnings"][0])
        else:
            warning = "No pick is still ambiguous between roles."
        return {
            "headline": "Draft complete: plan the early game.",
            "top_recommendation": f"{comps}, so set up vision before the first contested objective.",
            "flex_or_risk_warning": warning,
            "macro_angle": "; ".join(
                f"{comp['team']}: {comp['macro_profile']['early_objective_bias']}" for comp in (blue, red)
            )
            + ".",
        }

    def _flex_sentence(self, flex):
        name = self._champions[flex["champion_id"]].get("name", flex["champion_id"])
        return f"{flex['team']}'s {name} can still play {' or '.join(flex['possible_roles'])}."
