# Fearless-Draft-Organizer

This project is being rebuilt from scratch. The planned architecture and data structures are documented in [architecture.md](architecture.md); use that document as the reference when implementing components.

## Series draft state

`backend/draft_state.py` provides the series referee. Pass it the normalized champion and team catalogs from the data-ingestion component; each catalog can be a mapping keyed by ID or an iterable of IDs.

```python
from backend.draft_state import DraftStateMachine

draft = DraftStateMachine(champion_catalog, team_catalog)
state = draft.reset_series("C9", "T1", mode="hard", best_of=3)
state = draft.submit_action("Azir")
state = draft.undo_last_action()
```

Commands return detached dictionary snapshots with the current game, `step_index`, `next_turn`, `unavailable_now`, and computed `locked_blue` / `locked_red` lists. `advance_game(winner=None)` starts the next game only after all 20 actions; `swap_sides()` is restricted to the start of games after Game 1. Hard Fearless locks prior-game picks for both sides, while Soft Fearless follows the teams across side swaps. Prior-game bans are never Fearless locks. Invalid commands raise `DraftStateError` without changing the state.

## Pool squeeze analytics

`draft.analyze()` returns the analytics for the current state; call it after each command. It needs both catalogs as mappings keyed by ID, shaped like the `Champion` and `Team` objects in [architecture.md](architecture.md). The logic lives in `backend/analytics.py`.

- `squeeze_alerts`: per team, highest threat first; 0–1 remaining comfort picks is `critical`, 2 is `warning`, 3+ is `safe`. Players whose role is certainly filled are omitted.
- `flex_warnings`: multi-role picks with their `possible_roles`, pruned as the team fills other roles.
- `ban_recommendations`: up to 3 enemy comfort champions during ban turns. `ban_value` is `win_rate × games`, plus 50 if the ban leaves the player 1 or 0 comfort picks, plus 15 if the champion can still flex. Below 3 games, the win rate is pulled toward 50%.

## Champion and team data

```python
from backend.data_loader import load_catalogs

champions, teams = load_catalogs()
draft = DraftStateMachine(champions, teams)
```

- Champions come from Data Dragon `16.24.1`. If it cannot be reached, `backend/data/champions_cache.json` is used instead. Lane roles always come from that file, because Data Dragon has none; they are the roles each champion was played in during 2026 pro games (at least 5 games and 10% of its games, otherwise its most common role).
- `backend/data/teams_cache.json` holds Cloud9 (`C9`), T1 (`T1`), Gen.G (`GEN`), G2 Esports (`G2`), Bilibili Gaming (`BLG`) and Team Liquid (`TL`). Each player has their six most-played champions of 2026; where a starter changed, the most recent one is listed.
- Team data and lane roles were taken from [Leaguepedia](https://lol.fandom.com) (CC BY-SA) on 2027-01-01. They are a snapshot and do not update on their own.

## AI coach

```python
from backend.coach_copilot import CoachCopilot

coach = CoachCopilot(champions, teams)  # create once, so the cache is kept
brief = coach.brief(draft.snapshot(), draft.analyze())  # call only on "Ask AI Coach"
```

The brief has `headline`, `top_recommendation`, `flex_or_risk_warning`, `macro_angle` and `source` (`llm` or `fallback`).

- Set `GROQ_API_KEY` in the environment or in `backend/.env`. The environment wins, and a blank value turns the LLM off. `GROQ_MODEL` pins a single model; otherwise `openai/gpt-oss-20b` is used first with automatic rate-limit failover to `openai/gpt-oss-120b` and `qwen/qwen3.8-27b` inside the 4-second wall-clock budget.
- The LLM only receives the turn, current-game picks, the top 3 candidates (`ban_recommendations` or `pick_recommendations`), the enemy's critical and warning squeeze alerts, open flex picks and both teams' macro profiles. After the last pick it receives both comps and summarizes them.
- The deterministic fallback is used without a key, on any API error, after 4 seconds without a reply, or when the reply breaks the format or fails the post-validation guardrail. The reason is logged.
- The guardrail verifies grounded champion mentions across all four fields, rejects teams and players outside the active series, rejects cross-team or wrong-teammate player attribution, and blocks invented squeeze claims when no role is squeezed.
- LLM briefs are cached by mode, game, step, sides and every pick and ban so far. Fallbacks are not cached.

## Draft cockpit

```
pip install -r backend/requirements.txt
python -m backend.main
```

Open http://127.0.0.1:8000 (`HOST`, `PORT`, and `SERIES_STATE_FILE` can override defaults). `backend/main.py` serves `frontend/index.html` and persists the active series to `backend/data/.series_state.json` across server restarts.

- `/` focuses the search box, `Enter` picks or bans the first legal result, `Esc` clears the search, `Ctrl+Z` undoes and `?` triggers `Ask AI Coach`.
- Hovering a champion highlights the players whose comfort pool holds it.
- **Lock & Next Game** prompts to record the game winner (`Blue`, `Red`, or `Advance Without Winner`) and displays series scores and game winners on the G1–G5 timeline tabs.
- **Load Sample Game 1** replaces the series with C9 vs T1 (Hard Fearless, best of 5): a finished Game 1 and the first four bans of Game 2.

Run the tests with `python -m pytest -q backend/tests`.

## License

See [LICENSE](LICENSE).