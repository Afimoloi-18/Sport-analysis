"""Goals-based Poisson model (ITSS).

For one fixture it estimates how many goals each side should score, from league results only:
  league home/away scoring averages, each team's attack and defence strength (venue-adjusted,
  shrunk towards average when the sample is small). From the two expected-goal numbers it gives the
  probability of every market: 1, X, 2, 1X, X2, home scores, away scores.

Only games before kick-off are used, exactly like the live run.
"""
import math

MAX_GOALS = 10


def _pmf(lam, k):
    return math.exp(-lam) * lam ** k / math.factorial(k)


def league_averages(games):
    if not games:
        return 1.45, 1.15
    n = len(games)
    return sum(g["hg"] for g in games) / n, sum(g["ag"] for g in games) / n


def strengths(games, team_id, home_avg, away_avg, last_n=20, shrink=4.0):
    """Attack and defence ratings relative to the league (1.0 = average)."""
    mine = sorted((g for g in games if team_id in (g["home_id"], g["away_id"])), key=lambda g: g["date"], reverse=True)[:last_n]
    scored = conceded = exp_for = exp_against = 0.0
    for g in mine:
        if g["home_id"] == team_id:
            scored += g["hg"]; conceded += g["ag"]; exp_for += home_avg; exp_against += away_avg
        else:
            scored += g["ag"]; conceded += g["hg"]; exp_for += away_avg; exp_against += home_avg
    mean = (home_avg + away_avg) / 2
    att = (scored + shrink * mean) / (exp_for + shrink * mean)
    dfn = (conceded + shrink * mean) / (exp_against + shrink * mean)
    return att, dfn, len(mine)


def expected_goals(fixture, games, cfg=None):
    cfg = cfg or {}
    before = fixture["date"]
    seasons = {fixture["season"], fixture["season"] - 1}
    pool = [g for g in games if g["date"] < before and g["season"] in seasons]
    league = [g for g in pool if g["league_id"] == fixture["league_id"]] or pool
    home_avg, away_avg = league_averages(league)
    k, n = cfg.get("poisson_shrink", 4.0), cfg.get("poisson_last_n", 20)
    ah, dh, nh = strengths(pool, fixture["home_id"], home_avg, away_avg, n, k)
    aa, da, na = strengths(pool, fixture["away_id"], home_avg, away_avg, n, k)
    lam_h = home_avg * ah * da
    lam_a = away_avg * aa * dh
    return {"home": round(lam_h, 3), "away": round(lam_a, 3), "games": (nh, na)}


def markets(lam_h, lam_a):
    ph = [_pmf(lam_h, k) for k in range(MAX_GOALS + 1)]
    pa = [_pmf(lam_a, k) for k in range(MAX_GOALS + 1)]
    home = draw = away = 0.0
    for i, x in enumerate(ph):
        for j, y in enumerate(pa):
            p = x * y
            if i > j:
                home += p
            elif i == j:
                draw += p
            else:
                away += p
    tot = home + draw + away
    home, draw, away = home / tot, draw / tot, away / tot
    return {
        "1": home, "X": draw, "2": away, "1X": home + draw, "X2": away + draw,
        "home_scores": 1 - math.exp(-lam_h), "away_scores": 1 - math.exp(-lam_a),
    }


def predict(fixture, games, cfg=None):
    """Result markets use the light pull (calibrated for 1/X/2); team-to-score uses the strong pull
    (calibrated for scoring). One pull cannot serve both: the strong one inflates underdog wins."""
    cfg = cfg or {}
    xg = expected_goals(fixture, games, dict(cfg, poisson_shrink=cfg.get("poisson_shrink", 4.0)))
    xs = expected_goals(fixture, games, dict(cfg, poisson_shrink=cfg.get("poisson_shrink_score", 20.0)))
    p = markets(xg["home"], xg["away"])
    ps = markets(xs["home"], xs["away"])
    p["home_scores"], p["away_scores"] = ps["home_scores"], ps["away_scores"]
    return {"xg": xs, "xg_result": xg, "p": {k: round(v, 4) for k, v in p.items()}}


def outcome(market, hg, ag):
    return {
        "1": hg > ag, "X": hg == ag, "2": ag > hg, "1X": hg >= ag, "X2": ag >= hg,
        "home_scores": hg > 0, "away_scores": ag > 0,
    }[market]
