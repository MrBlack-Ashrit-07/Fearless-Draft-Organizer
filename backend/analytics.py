ROLES = ("Top", "Jungle", "Mid", "ADC", "Support")
SIDES = ("blue", "red")
SQUEEZE_BONUS = 50
FLEX_BONUS = 15
MIN_SAMPLE_GAMES = 3
NEUTRAL_WIN_RATE = 0.5
TOP_BAN_COUNT = 3
POOL_EXHAUSTED_MESSAGE = "Pool Exhausted — Forced Off-Meta"


def analyze_draft(state, teams, champions):
    """Compute squeeze alerts, flex warnings and ban/pick targets from a state snapshot."""
    game = state["games"][-1]
    squeeze_alerts = {}
    flex_warnings = []
    filled_roles = {}

    for side in SIDES:
        team_id = state[f"{side}_team_id"]
        picks = game[f"{side}_picks"]
        possible_roles, filled_roles[side] = _resolve_roles(picks, champions)
        flex_warnings.extend(_flex_warnings(team_id, side, picks, possible_roles, champions))

        unavailable = set(state["unavailable_now"]) | set(state[f"locked_{side}"])
        squeeze_alerts[team_id] = _squeeze_alerts(
            teams[team_id], team_id, unavailable, filled_roles[side], champions
        )

    return {
        "squeeze_alerts": squeeze_alerts,
        "flex_warnings": flex_warnings,
        "ban_recommendations": _ban_recommendations(state, squeeze_alerts, filled_roles, teams, champions),
        "pick_recommendations": _pick_recommendations(state, squeeze_alerts, filled_roles, teams, champions),
    }


def _resolve_roles(picks, champions):
    """Return each pick's possible roles and the roles that are certainly filled.

    Every way of giving picks distinct roles is considered, keeping those that
    place the most picks, so pruning also follows chains of flex picks.
    """
    assignments = [()]
    for champion_id in picks:
        assignments = [
            assignment + (role,)
            for assignment in assignments
            for role in (*champions[champion_id]["roles"], None)
            if role is None or role not in assignment
        ]

    most_placed = max(sum(role is not None for role in item) for item in assignments)
    best = [item for item in assignments if sum(role is not None for role in item) == most_placed]

    possible_roles = [
        [role for role in champions[champion_id]["roles"] if any(item[index] == role for item in best)]
        for index, champion_id in enumerate(picks)
    ]
    filled = set.intersection(*(set(item) - {None} for item in best))
    return possible_roles, filled


def _flex_warnings(team_id, side, picks, possible_roles, champions):
    return [
        {
            "team_id": team_id,
            "side": side,
            "slot": index + 1,
            "champion_id": champion_id,
            "possible_roles": roles,
            "resolved": len(roles) == 1,
        }
        for index, (champion_id, roles) in enumerate(zip(picks, possible_roles))
        if len(champions[champion_id]["roles"]) >= 2
    ]


def _weight(entry):
    """Win rate times games, pulling small samples toward a neutral win rate."""
    games = entry["games"]
    win_rate = entry["win_rate"]
    if games < MIN_SAMPLE_GAMES:
        win_rate = NEUTRAL_WIN_RATE + (win_rate - NEUTRAL_WIN_RATE) * games / MIN_SAMPLE_GAMES
    return win_rate * games


def _comfort_entries(player, unavailable, champions):
    return [
        entry
        for entry in player["pool"]
        if entry["is_comfort"]
        and entry["champion_id"] in champions
        and entry["champion_id"] not in unavailable
    ]


def _squeeze_status(remaining):
    if remaining <= 1:
        return "critical"
    if remaining == 2:
        return "warning"
    return "safe"


def _squeeze_message(player_name, remaining):
    if remaining == 0:
        return POOL_EXHAUSTED_MESSAGE
    return f"{player_name} has {_count(remaining, 'comfort pick')} left"


def _count(number, noun):
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _squeeze_alerts(team, team_id, unavailable, filled_roles, champions):
    ranked = []
    for role in ROLES:
        if role in filled_roles:
            continue
        player = team["roster"][role]
        entries = _comfort_entries(player, unavailable, champions)
        remaining = list(dict.fromkeys(entry["champion_id"] for entry in entries))
        alert = {
            "team_id": team_id,
            "role": role,
            "player_name": player["player_name"],
            "status": _squeeze_status(len(remaining)),
            "remaining_count": len(remaining),
            "remaining_champions": remaining,
            "message": _squeeze_message(player["player_name"], len(remaining)),
        }
        best_weight = max((_weight(entry) for entry in entries), default=0)
        ranked.append(((len(remaining), -best_weight), alert))

    return [alert for _, alert in sorted(ranked, key=lambda item: item[0])]


def _ban_recommendations(state, squeeze_alerts, filled_roles, teams, champions):
    next_turn = state["next_turn"]
    if next_turn is None or next_turn["action"] != "ban":
        return []

    acting_side = next_turn["side"]
    enemy_side = "red" if acting_side == "blue" else "blue"
    enemy_id = state[f"{enemy_side}_team_id"]
    # The referee rejects champions locked for the acting side, so never suggest them.
    unavailable = (
        set(state["unavailable_now"])
        | set(state[f"locked_{enemy_side}"])
        | set(state[f"locked_{acting_side}"])
    )

    targets = {}
    for alert in squeeze_alerts[enemy_id]:
        player = teams[enemy_id]["roster"][alert["role"]]
        for entry in _comfort_entries(player, unavailable, champions):
            target = _score_target(entry, alert, enemy_id, filled_roles[enemy_side], champions)
            current = targets.get(target["champion_id"])
            if current is None or target["ban_value"] > current["ban_value"]:
                targets[target["champion_id"]] = target

    return sorted(targets.values(), key=lambda item: (-item["ban_value"], item["champion_id"]))[:TOP_BAN_COUNT]


def _pick_recommendations(state, squeeze_alerts, filled_roles, teams, champions):
    """Rank the acting team's legal comfort picks for its open roles."""
    next_turn = state["next_turn"]
    if next_turn is None or next_turn["action"] != "pick":
        return []

    side = next_turn["side"]
    team_id = state[f"{side}_team_id"]
    unavailable = set(state["unavailable_now"]) | set(state[f"locked_{side}"])

    targets = {}
    for alert in squeeze_alerts[team_id]:
        player = teams[team_id]["roster"][alert["role"]]
        for entry in _comfort_entries(player, unavailable, champions):
            champion_id = entry["champion_id"]
            open_roles = [role for role in champions[champion_id]["roles"] if role not in filled_roles[side]]
            flex_bonus = FLEX_BONUS if len(open_roles) >= 2 else 0
            value = _weight(entry) + flex_bonus
            if champion_id in targets and targets[champion_id]["pick_value"] >= value:
                continue
            reason = (
                f"Comfort pick for {alert['player_name']}; "
                f"{entry['win_rate']:.0%} WR across {_count(entry['games'], 'game')}"
            )
            if flex_bonus:
                reason += f"; flexes {'/'.join(open_roles)}"
            targets[champion_id] = {
                "champion_id": champion_id,
                "team_id": team_id,
                "player_name": alert["player_name"],
                "role": alert["role"],
                "win_rate": entry["win_rate"],
                "games": entry["games"],
                "pick_value": value,
                "reason": reason,
            }

    return sorted(targets.values(), key=lambda item: (-item["pick_value"], item["champion_id"]))[:TOP_BAN_COUNT]


def _score_target(entry, alert, team_id, filled_roles, champions):
    champion_id = entry["champion_id"]
    champion = champions[champion_id]
    remaining_after = alert["remaining_count"] - 1
    open_roles = [role for role in champion["roles"] if role not in filled_roles]

    base_value = _weight(entry)
    squeeze_bonus = SQUEEZE_BONUS if remaining_after <= 1 else 0
    flex_bonus = FLEX_BONUS if len(open_roles) >= 2 else 0

    if squeeze_bonus:
        reason = f"Drops {alert['player_name']} to {_count(remaining_after, 'comfort pick')}"
    else:
        reason = f"Targets {alert['player_name']}"
    reason += f"; {entry['win_rate']:.0%} WR across {_count(entry['games'], 'game')}"
    if flex_bonus:
        reason += f"; flexes {'/'.join(open_roles)}"

    return {
        "champion_id": champion_id,
        "team_id": team_id,
        "player_name": alert["player_name"],
        "role": alert["role"],
        "win_rate": entry["win_rate"],
        "games": entry["games"],
        "remaining_after_ban": remaining_after,
        "base_value": base_value,
        "squeeze_bonus": squeeze_bonus,
        "flex_bonus": flex_bonus,
        "ban_value": base_value + squeeze_bonus + flex_bonus,
        "reason": reason,
    }
