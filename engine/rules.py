"""The rulebook. Pure functions over normalised league games.

A game is a dict: id, date (ISO string), season, league_id, home_id, away_id, home, away, hg, ag.
Only finished men's professional LEAGUE games may be passed in.

Rulebook (agreed):
  Gate   backed team scored >= 10 goals in its last 5 league games, else cut.
  Rule 1 common opponents from each team's last 10 league games. Result vs each shared
         opponent (W > D > L, margins ignored; most recent meeting if played twice).
         Pass if better against >= 1 and worse against none.
  Rule 2 H2H: last 3 league meetings within current + previous season; >= 2 wins.
         Fewer than 2 meetings in the window = fail.
  Rule 3 form: last 5 league games, >= 3 wins and <= 1 loss.
  Verdict  Home 3/3 with 12+ goals and season PPG 1.0+ above opponent = 1, other home 3/3 = 1X | Home 2/3 = 1X | Away 3/3 with <= 5 conceded in last 5 = X2 | Away 2/3 = cut | < 2/3 = cut.
  Ranking  home 1, then home 1X, then away X2.
"""

RANK = {"W": 2, "D": 1, "L": 0}


def outcome(game, team_id):
    if game["home_id"] == team_id:
        gf, ga = game["hg"], game["ag"]
    else:
        gf, ga = game["ag"], game["hg"]
    return ("W" if gf > ga else "D" if gf == ga else "L"), gf, ga


def opponent(game, team_id):
    if game["home_id"] == team_id:
        return game["away_id"], game["away"]
    return game["home_id"], game["home"]


def last_games(games, team_id, before, n):
    mine = [g for g in games if (g["home_id"] == team_id or g["away_id"] == team_id) and g["date"] < before]
    mine.sort(key=lambda g: g["date"], reverse=True)
    return mine[:n]


def ppg(games, team_id, season, before):
    gs = [g for g in games if g["season"] == season and g["date"] < before and team_id in (g["home_id"], g["away_id"])]
    if not gs:
        return None
    return round(sum({"W": 3, "D": 1, "L": 0}[outcome(g, team_id)[0]] for g in gs) / len(gs), 2)


def season_games_ok(games, h, a, season, before, cfg):
    need = cfg.get("mismatch_min_games", 5)
    n = lambda t: sum(1 for g in games if g["season"] == season and g["date"] < before and t in (g["home_id"], g["away_id"]))
    return n(h) >= need and n(a) >= need


def conceded(games, team_id):
    return sum(outcome(g, team_id)[2] for g in games)


def gate(games5, team_id, cfg):
    goals = sum(outcome(g, team_id)[1] for g in games5)
    ok = len(games5) >= cfg["gate_last_n"] and goals >= cfg["gate_min_goals"]
    return {"pass": ok, "goals": goals, "games": len(games5)}


def form(games5, team_id, cfg):
    res = [outcome(g, team_id)[0] for g in games5]
    w, d, l = res.count("W"), res.count("D"), res.count("L")
    ok = len(res) >= cfg["form_last_n"] and w >= cfg["form_min_wins"] and l <= cfg["form_max_losses"]
    return {"pass": ok, "string": "".join(res), "w": w, "d": d, "l": l}


def _results_by_opponent(games10, team_id):
    out = {}
    for g in sorted(games10, key=lambda g: g["date"], reverse=True):  # most recent first wins
        oid, oname = opponent(g, team_id)
        if oid not in out:
            r, gf, ga = outcome(g, team_id)
            out[oid] = {"name": oname, "res": r, "score": f"{gf}-{ga}", "date": g["date"][:10]}
    return out


def common_opponents(home10, home_id, away10, away_id, need_better=1):
    """Returns per-side pass flags plus the comparison table."""
    rh = _results_by_opponent(home10, home_id)
    ra = _results_by_opponent(away10, away_id)
    shared = (set(rh) & set(ra)) - {home_id, away_id}
    rows, home_better, away_better = [], 0, 0
    for oid in shared:
        h, a = rh[oid], ra[oid]
        if RANK[h["res"]] > RANK[a["res"]]:
            edge = "home"
            home_better += 1
        elif RANK[h["res"]] < RANK[a["res"]]:
            edge = "away"
            away_better += 1
        else:
            edge = "level"
        rows.append({"opponent": h["name"], "home": h, "away": a, "edge": edge})
    rows.sort(key=lambda r: r["opponent"])
    return {
        "home_pass": home_better >= need_better and away_better == 0 and bool(shared),
        "away_pass": away_better >= need_better and home_better == 0 and bool(shared),
        "home_better": home_better,
        "away_better": away_better,
        "rows": rows,
    }


def head_to_head(games, home_id, away_id, seasons, before, cfg):
    meets = [
        g for g in games
        if {g["home_id"], g["away_id"]} == {home_id, away_id} and g["season"] in seasons and g["date"] < before
    ]
    meets.sort(key=lambda g: g["date"], reverse=True)
    last = meets[: cfg["h2h_last_n"]]
    hw = sum(1 for g in last if outcome(g, home_id)[0] == "W")
    aw = sum(1 for g in last if outcome(g, away_id)[0] == "W")
    enough = len(last) >= cfg["h2h_min_meetings"]
    need = min(cfg["h2h_min_wins"], len(last))  # with a single meeting, it must have been won
    return {
        "home_pass": enough and need > 0 and hw >= need,
        "away_pass": enough and need > 0 and aw >= need,
        "meetings": [
            {"date": g["date"][:10], "home": g["home"], "away": g["away"], "score": f'{g["hg"]}-{g["ag"]}'}
            for g in last
        ],
        "home_wins": hw,
        "away_wins": aw,
    }


def evaluate(fixture, games, cfg):
    """fixture: dict with home_id, away_id, home, away, date, season. games: all known league games."""
    h, a, before = fixture["home_id"], fixture["away_id"], fixture["date"]
    seasons = {fixture["season"], fixture["season"] - 1}

    h5 = last_games(games, h, before, cfg["form_last_n"])
    a5 = last_games(games, a, before, cfg["form_last_n"])
    h10 = last_games(games, h, before, cfg["common_last_n"])
    a10 = last_games(games, a, before, cfg["common_last_n"])

    side = {}
    co = common_opponents(h10, h, a10, a, cfg.get("common_need_better", 1))
    hh = head_to_head(games, h, a, seasons, before, cfg)
    for key, tid, g5 in (("home", h, h5), ("away", a, a5)):
        gt = gate(g5, tid, cfg)
        fm = form(g5, tid, cfg)
        r1, r2, r3 = co[f"{key}_pass"], hh[f"{key}_pass"], fm["pass"]
        side[key] = {"gate": gt, "form": fm, "r1": r1, "r2": r2, "r3": r3, "score": int(r1) + int(r2) + int(r3)}

    H, A = side["home"], side["away"]
    hp, ap = ppg(games, h, fixture["season"], before), ppg(games, a, fixture["season"], before)
    gap = round(hp - ap, 2) if hp is not None and ap is not None else None
    H["ppg"], A["ppg"] = hp, ap
    A["conceded5"] = conceded(a5, a)
    H["conceded5"] = conceded(h5, h)
    home_ok = H["gate"]["pass"] and H["score"] >= 2
    away_live = A["gate"]["pass"] and A["score"] >= 2

    verdict, backed, reason = None, None, ""
    if home_ok and away_live:
        reason = "Conflict: both teams pass 2+ rules"
    elif home_ok:
        straight = (H["score"] == 3 and H["gate"]["goals"] >= cfg.get("straight_win_min_goals", 0)
                    and gap is not None and gap >= cfg.get("straight_win_min_ppg_gap", 0))
        backed, verdict = "home", ("1" if straight else "1X")
    elif A["gate"]["pass"] and (A["score"] == 3 or (cfg.get("away_allow_two") and A["score"] == 2)):
        if A["conceded5"] <= cfg.get("away_max_conceded5", 99):
            backed, verdict = "away", "X2"
        else:
            reason = f'Away 3/3 but leaky defence ({A["conceded5"]} conceded in last 5)'
    else:
        reason = _cut_reason(H, A)

    # strength layer (Dec 2026 peel test): backed team must be clearly stronger on points per game this season
    min_edge = cfg.get("min_ppg_edge")
    if verdict and min_edge is not None:
        edge = None if gap is None else (gap if backed == "home" else -gap)
        if edge is None or edge < min_edge:
            reason = f"Not clearly stronger on points per game ({'no data' if edge is None else f'{edge:+.2f}'}, need +{min_edge})"
            verdict, backed = None, None

    # mismatch: a much stronger side is bet to win outright instead of double chance
    mm = cfg.get("mismatch_ppg_gap")
    if mm and verdict in ("1X", "X2") and gap is not None and season_games_ok(games, h, a, fixture["season"], before, cfg):
        edge = gap if backed == "home" else -gap
        if edge >= mm:
            verdict = "1" if backed == "home" else "2"
            reason = f"Mismatch upgrade: {edge:.2f} points per game stronger"

    # v4 trump card: common opponents (off unless the v4 profile switches these on)
    if verdict and cfg.get("co_veto"):
        opp = "away" if backed == "home" else "home"
        if co[f"{opp}_pass"]:
            reason = "Common opponents favour the opponent (veto)"
            verdict, backed = None, None
    if verdict in ("1", "2") and cfg.get("straight_needs_co"):
        shared_ok = len(co["rows"]) >= cfg.get("co_min_shared_upgrade", 2)
        if not (co[f"{backed}_pass"] and shared_ok):
            verdict = "1X" if backed == "home" else "X2"
            reason = "Straight win needs common opponents in our favour (2+ shared): double chance instead"

    return {
        "verdict": verdict,
        "backed": backed,
        "reason": reason,
        "home": H,
        "away": A,
        "common": co,
        "h2h": hh,
        "history": {"home_games": len(h10), "away_games": len(a10)},
        "ppg_gap": gap,
    }


def _cut_reason(H, A):
    def why(s, label):
        if not s["gate"]["pass"]:
            if s["gate"]["games"] < 5:
                return f"{label}: under 5 league games on record"
            return f'{label}: gate fail ({s["gate"]["goals"]} goals in last 5)'
        return f'{label}: {s["score"]}/3 rules'

    if A["gate"]["pass"] and A["score"] == 2:
        return "Away 2/3 (downgraded to cut)"
    return f'{why(H, "Home")}; {why(A, "Away")}'


def rank_key(item):
    order = {"1": 0, "2": 1, "H1.5": 2, "A1.5": 2, "1X": 3, "X2": 4, "H0.5": 5, "A0.5": 5}
    ev = item["eval"]
    backed = ev[ev["backed"]]
    return (order[ev["verdict"]], -backed["score"], -backed["gate"]["goals"], item["fixture"]["date"])


# ---------------------------------------------------------------------------------------------
# Ruleset v2 (Dec 2026): up to 6 checks per side, at most ONE may fail.
#   goals   avg >= 1.6 goals/game in this season's league games (last 5 if < 5 played this season)
#   form    unbeaten in last 3 league games
#   table   in the top third of its league table
#   higher  higher in the table than the opponent; cup tie across leagues: plays in the bigger league
#   h2h     2 of last 3 meetings won (single meeting must be won) - only if they have met
#   common  better vs >= 1 shared opponent, worse vs none - only if they share opponents
# ---------------------------------------------------------------------------------------------
import math


def league_table(games, league_id, season, before):
    """{team_id: {"pos", "n", "pts"}} built from finished league games before kick-off."""
    t = {}
    for g in games:
        if g["league_id"] != league_id or g["season"] != season or g["date"] >= before:
            continue
        for tid, gf, ga in ((g["home_id"], g["hg"], g["ag"]), (g["away_id"], g["ag"], g["hg"])):
            r = t.setdefault(tid, {"pts": 0, "gd": 0, "gf": 0, "p": 0})
            r["p"] += 1
            r["gf"] += gf
            r["gd"] += gf - ga
            r["pts"] += 3 if gf > ga else 1 if gf == ga else 0
    order = sorted(t, key=lambda k: (-t[k]["pts"], -t[k]["gd"], -t[k]["gf"]))
    return {tid: {"pos": i + 1, "n": len(order), "pts": t[tid]["pts"]} for i, tid in enumerate(order)}


def _season_goal_avg(games, tid, season, before, min_season=5):
    mine = [g for g in games if tid in (g["home_id"], g["away_id"]) and g["date"] < before]
    cur = [g for g in mine if g["season"] == season]
    use = cur if len(cur) >= min_season else sorted(mine, key=lambda g: g["date"], reverse=True)[:5]
    if len(use) < 3:
        return None, len(use)
    return round(sum(outcome(g, tid)[1] for g in use) / len(use), 2), len(use)


def evaluate_v2(fixture, games, cfg, tables=None, team_league=None):
    """tables: {team_id: {"pos","n","pts"}} (computed from games when omitted).
    team_league: {team_id: league_id} for cup ties (bigger league = lower league id, a heuristic)."""
    h, a, before, season = fixture["home_id"], fixture["away_id"], fixture["date"], fixture["season"]
    if tables is None:
        tables = league_table(games, fixture["league_id"], season, before)
    h10 = last_games(games, h, before, cfg["common_last_n"])
    a10 = last_games(games, a, before, cfg["common_last_n"])
    co = common_opponents(h10, h, a10, a, cfg.get("common_need_better", 1))
    hh = head_to_head(games, h, a, {season, season - 1}, before, cfg)
    min_avg = cfg.get("v2_min_goal_avg", 1.6)
    third = cfg.get("v2_table_fraction", 1 / 3)
    tl = team_league or {}

    side = {}
    for key, tid, oid in (("home", h, a), ("away", a, h)):
        checks = []
        avg, n = _season_goal_avg(games, tid, season, before)
        checks.append(("Goals", None if avg is None else avg >= min_avg, f" {avg}/game" if avg is not None else " no data"))
        g3 = last_games(games, tid, before, 3)
        res3 = "".join(outcome(g, tid)[0] for g in g3)
        checks.append(("Form", None if len(g3) < 3 else "L" not in res3, f" {res3}"))
        tr = tables.get(tid)
        checks.append(("Table", None if not tr else tr["pos"] <= math.ceil(tr["n"] * third),
                       f' {tr["pos"]}/{tr["n"]}' if tr else " no table"))
        lt, lo = tl.get(tid), tl.get(oid)
        if lt and lo and lt != lo:
            checks.append(("Bigger league", lt < lo, ""))
        else:
            to = tables.get(oid)
            checks.append(("Higher", None if not (tr and to) else tr["pos"] < to["pos"],
                           f' {tr["pos"]} v {to["pos"]}' if tr and to else ""))
        met = len(hh["meetings"])
        checks.append(("H2H", None if met == 0 else hh[f"{key}_pass"], f' {hh[f"{key}_wins"]} of {met}' if met else " never met"))
        shared = len(co["rows"])
        better = co["home_better"] if key == "home" else co["away_better"]
        worse = co["away_better"] if key == "home" else co["home_better"]
        checks.append(("Common opp.", None if shared == 0 else co[f"{key}_pass"], f" +{better}/-{worse}" if shared else " none"))
        avail = [c for c in checks if c[1] is not None]
        fails = sum(1 for c in avail if not c[1])
        g5 = last_games(games, tid, before, 5)
        side[key] = {"checks": checks, "available": len(avail), "fails": fails, "score": len(avail) - fails,
                     "eligible": fails <= cfg.get("v2_max_fails", 1) and len(avail) >= cfg.get("v2_min_checks", 4),
                     "gate": {"pass": bool(avg and avg >= min_avg), "goals": avg or 0, "games": n},
                     "form": form(g5, tid, cfg), "r1": bool(co[f"{key}_pass"]), "r2": bool(hh[f"{key}_pass"]),
                     "r3": "L" not in res3 and len(g3) == 3, "table": tr}

    H, A = side["home"], side["away"]
    hp, ap = ppg(games, h, season, before), ppg(games, a, season, before)
    gap = round(hp - ap, 2) if hp is not None and ap is not None else None
    H["ppg"], A["ppg"] = hp, ap

    verdict, backed, reason = None, None, ""
    if H["eligible"] and A["eligible"]:
        reason = "Conflict: both sides pass"
    elif H["eligible"] or A["eligible"]:
        backed = "home" if H["eligible"] else "away"
        verdict = bet_type_v2(backed, side[backed]["fails"], side[backed]["gate"]["goals"] or 0, cfg)
        if not verdict:
            reason = "Away with 1 failure and under 2.4 goals a game (cut by the backtest)"
            backed = None
    else:
        best = min((H, A), key=lambda s: (not s["eligible"], s["fails"]))
        who = "Away" if best is A else "Home"
        failed = ", ".join(c[0] for c in best["checks"] if c[1] is False)
        reason = "Away has 1 failure (away needs a clean sheet of checks)" if A["eligible"] else \
            f'{who}: {best["fails"]} failures ({failed})' + (f' / only {best["available"]} checks' if best["available"] < cfg.get("v2_min_checks", 4) else "")

    mm = cfg.get("mismatch_ppg_gap")
    if mm and verdict in ("1X", "X2") and gap is not None and season_games_ok(games, h, a, season, before, cfg):
        edge = gap if backed == "home" else -gap
        if edge >= mm:
            verdict = "1" if backed == "home" else "2"
            reason = f"Mismatch upgrade: {edge:.2f} points per game stronger"

    return {"verdict": verdict, "backed": backed, "reason": reason, "home": H, "away": A, "common": co, "h2h": hh,
            "history": {"home_games": len(h10), "away_games": len(a10)}, "ppg_gap": gap, "ruleset": "v2"}


def evaluate_any(fixture, games, cfg, **kw):
    """v1 = current live rules; v4 = v1 + common-opponent veto/upgrade (flags from the v4 profile)."""
    if cfg.get("ruleset") == "v2":
        return evaluate_v2(fixture, games, cfg, **kw)
    return evaluate(fixture, games, cfg)


def bet_type_v2(side, fails, avg, cfg):
    """Bet type from the 28-day backtest (Dec 2026): failures x venue x scoring average.
    H/A = home/away team; 0.5 / 1.5 = team total goals over."""
    hi, mid = cfg.get("v2_avg_high", 2.4), cfg.get("v2_avg_mid", 1.8)
    t = "H" if side == "home" else "A"
    if fails == 0:
        if side == "home":
            return "1" if avg >= mid else "1X"
        if avg > hi:
            return "2"
        return "X2" if avg >= mid else "A0.5"
    # one failure
    if side == "home":
        return "H0.5" if avg >= mid else "1X"
    return "A0.5" if avg > hi else None


def over15_alternative(verdict, side_eval, cfg):
    """Teams averaging over 2.4 with no failures: team over 1.5 is logged as an alternative bet."""
    return side_eval["fails"] == 0 and (side_eval["gate"]["goals"] or 0) > cfg.get("v2_avg_high", 2.4)
