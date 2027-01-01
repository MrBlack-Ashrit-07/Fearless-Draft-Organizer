1. The Champion Object (Static Reference Catalog)
One global dictionary of all ~170 champions (pulled once from Riot Data Dragon or cached locally). Keeping this separate from team data prevents duplicating image URLs and roles everywhere.

id: string — The exact Riot Data Dragon key (e.g., "KSante", "MonkeyKing", "LeeSin"). Fixes all image URL bugs forever.

name: string — Display name shown to the coach (e.g., "K'Sante", "Wukong", "Lee Sin").

roles: list[string] — Ordered list of viable roles (e.g., ["Top", "Mid"] or ["Jungle", "Support"]).

Why a list instead of one string? If len(roles) > 1, your Pool Squeeze Engine and UI automatically know it's a Flex Pick.

icon_url: string — Direct CDN link for the portrait.

2. The Team & PlayerPool Object (Scouting Data)
What Component 1 (Data Ingestion) outputs for every pro team, whether it comes from your mock file today or the live GRID API later.

team_id: string — Short key (e.g., "C9", "T1").

name: string — Full team name (e.g., "Cloud9").

region: string — e.g., "LTA", "LCK", "LEC".

macro_profile: object — Structured tendencies rather than just a raw text blob (gives Component 4 much cleaner facts):

early_objective_bias: string (e.g., "Dragon Priority (68%)" or "Grubs/Herald Priority")

avg_game_time_min: float (e.g., 31.4)

notes: string (1-sentence human-readable summary for the AI Coach).

roster: map[Role -> Player] — Fixed keys: "Top", "Jungle", "Mid", "ADC", "Support".

player_name: string (e.g., "Blaber").

pool: list[object] — Each entry represents that player's historical comfort on a champion:

champion_id: string (links directly to Object #1)

games: int (sample size)

win_rate: float (0.0 to 1.0)

is_comfort: bool — Pre-computed flag (e.g., true if games >= 3 or win_rate >= 0.55). Keeping this explicit lets you tune what "comfort" means in one place.

3. The SeriesState Object (Live Draft Spine)
The single source of truth owned by Component 2 (State Machine) and read by Components 3, 4, and 5.

series_id: string — Unique session identifier.

mode: "hard" | "soft" — Hard locks previously picked champs for both teams; Soft locks only for the team that played them.

best_of: 3 | 5 — Series length cap.

blue_team_id / red_team_id: string — Note: stored separately from the match teams so you can add a "Swap Sides" button between Game 1 and Game 2 without losing history.

current_game_number: int (1 to 5).

games: list[GameDraft] — Every game in the series:

blue_bans / red_bans: list[champion_id] (up to 5 each)

blue_picks / red_picks: list[champion_id] (up to 5 each)

winner: "blue" | "red" | null

derived (computed on read, never manually edited):

step_index: int (0 to 20)

next_turn: { "side": "blue"|"red", "action": "ban"|"pick", "slot": 1..5 } | null

locked_blue / locked_red: list[champion_id] — Champions banned from previous games under the active mode.

unavailable_now: list[champion_id] — Everything picked/banned in the current game.