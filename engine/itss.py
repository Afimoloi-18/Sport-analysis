"""ITSS paper trading: probability versus price, every option recorded, no real money.

For every team in every checked match:
  - Poisson probability for three bets on that team: it scores (Over 0.5), double chance, straight win
  - median bookmaker odds for each, and expected value = probability x odds - 1
  - the best-value option; it qualifies when that value is at least `itss_min_ev` (default 5%)
All options are logged (qualified or not) so strategies can be compared later on the same matches:
  always team-to-score, always double chance, always straight win, best value.
Two-selection combinations of qualified singles (different matches) are logged separately.
"""
import csv
import os
import statistics
from html import escape as e

from . import poisson
from .api import ApiError, BudgetExceeded
from .data import norm, red_cards

SINGLES = os.path.join("data", "itss_singles.csv")
COMBOS = os.path.join("data", "itss_combos.csv")
S_FIELDS = ["date", "fixture_id", "kickoff", "country", "league", "team", "side", "opponent", "xg_for", "xg_against",
            "p_score", "o_score", "ev_score", "p_dc", "o_dc", "ev_dc", "p_win", "o_win", "ev_win",
            "best", "best_ev", "qualified", "rules_bet", "score", "goals", "red_card",
            "res_score", "res_dc", "res_win", "status"]
C_FIELDS = ["date", "leg1", "leg2", "odds", "p_model", "status", "result"]

BETS = {  # (market name in the feed, value) per option and side
    ("score", "home"): ("Home Team Score a Goal", "Yes"), ("score", "away"): ("Away Team Score a Goal", "Yes"),
    ("dc", "home"): ("Double Chance", "Home/Draw"), ("dc", "away"): ("Double Chance", "Draw/Away"),
    ("win", "home"): ("Match Winner", "Home"), ("win", "away"): ("Match Winner", "Away"),
}
MARKET = {("score", "home"): "home_scores", ("score", "away"): "away_scores", ("dc", "home"): "1X",
          ("dc", "away"): "X2", ("win", "home"): "1", ("win", "away"): "2"}


def _read(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def _write(path, rows, fields):
    os.makedirs("data", exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def fetch_odds(api, fixture_id):
    """Median price across bookmakers for each of our six bets (median: no cherry-picking the best price)."""
    try:
        resp = api.get("/odds", fixture=fixture_id)
    except ApiError:
        return {}
    found = {k: [] for k in BETS}
    for item in resp:
        for bk in item.get("bookmakers", []):
            for bet in bk.get("bets", []):
                for key, (name, value) in BETS.items():
                    if bet.get("name") == name:
                        for v in bet.get("values", []):
                            if v.get("value") == value:
                                try:
                                    found[key].append(float(v["odd"]))
                                except (TypeError, ValueError):
                                    pass
    return {k: round(statistics.median(v), 2) for k, v in found.items() if v}


def run(api, evaluated, day, cfg, log, reserve=60):
    """evaluated: list of (fixture, games, rules_eval). Logs every side; returns today's qualified singles."""
    min_ev = cfg.get("itss_min_ev", 0.05)
    rows = [r for r in _read(SINGLES) if not (r["date"] == day and r["status"] == "pending")]
    have = {(r["fixture_id"], r["side"]) for r in rows}
    new, calls = [], 0
    for f, games, ev in evaluated:
        if (str(f["id"]), "home") in have:
            continue
        pr = poisson.predict(f, games, cfg.get("rules"))
        if min(pr["xg"]["games"]) < 5:
            continue
        if api.left() <= reserve:
            log("ITSS: stopped fetching odds to keep a reserve of calls")
            break
        try:
            odds = fetch_odds(api, f["id"])
            calls += 1
        except BudgetExceeded:
            break
        if not odds:
            continue
        for side in ("home", "away"):
            opp = "away" if side == "home" else "home"
            r = {"date": day, "fixture_id": f["id"], "kickoff": f["date"], "country": f["country"], "league": f["league"],
                 "team": f[side], "side": side, "opponent": f[opp], "xg_for": pr["xg"][side], "xg_against": pr["xg"][opp],
                 "rules_bet": ev["verdict"] if ev.get("backed") == side else "", "status": "pending"}
            best, best_ev = "", None
            for opt in ("score", "dc", "win"):
                p = pr["p"][MARKET[(opt, side)]]
                o = odds.get((opt, side))
                r[f"p_{opt}"] = round(p, 4)
                r[f"o_{opt}"] = o or ""
                if o:
                    val = round(p * o - 1, 4)
                    r[f"ev_{opt}"] = val
                    # trust guards: only likely outcomes, and never far from the market's own view
                    # (a big disagreement with the bookmaker is far more often model error than value)
                    trusted = (p >= cfg.get("itss_min_prob", 0.5) and p - 1 / o <= cfg.get("itss_max_gap", 0.12)
                               and opt in cfg.get("itss_options", ["score", "dc", "win"])
                               and cfg.get("itss_min_odds", 1.0) <= o <= cfg.get("itss_max_odds", 100.0))
                    if trusted and (best_ev is None or val > best_ev):
                        best, best_ev = opt, val
            r["best"], r["best_ev"] = best, best_ev if best_ev is not None else ""
            r["qualified"] = "yes" if best_ev is not None and best_ev >= min_ev else "no"
            new.append(r)
    rows += new
    _write(SINGLES, rows, S_FIELDS)
    q = sorted((r for r in new if r["qualified"] == "yes"), key=lambda r: -float(r["best_ev"]))
    log(f"ITSS: {len(new)} teams priced ({calls} odds calls), {len(q)} qualified at {int(min_ev * 100)}%+ value")
    _make_combos(q, day)
    return q


def _make_combos(q, day):
    """Pair qualified singles in value order, never two from the same match."""
    combos = [c for c in _read(COMBOS) if not (c["date"] == day and c["status"] == "pending")]
    pool = list(q)
    while len(pool) >= 2:
        a = pool.pop(0)
        j = next((i for i, b in enumerate(pool) if b["fixture_id"] != a["fixture_id"]), None)
        if j is None:
            break
        b = pool.pop(j)
        oa, ob = float(a[f"o_{a['best']}"]), float(b[f"o_{b['best']}"])
        pa, pb = float(a[f"p_{a['best']}"]), float(b[f"p_{b['best']}"])
        leg = lambda r: f'{r["fixture_id"]}:{r["side"]}:{r["best"]}'
        combos.append({"date": day, "leg1": leg(a), "leg2": leg(b), "odds": round(oa * ob, 2),
                       "p_model": round(pa * pb, 4), "status": "pending", "result": ""})
    _write(COMBOS, combos, C_FIELDS)


def settle(api, log):
    rows = _read(SINGLES)
    pend = sorted({r["fixture_id"] for r in rows if r["status"] == "pending"})
    done = {}
    for i in range(0, len(pend), 20):
        try:
            resp = api.get("/fixtures", ids="-".join(pend[i:i + 20]))
        except (ApiError, BudgetExceeded) as ex:
            log(f"ITSS settle stopped: {ex}")
            break
        for raw in resp:
            g = norm(raw)
            if g["status"] in ("FT", "AET", "PEN") and g["hg"] is not None:
                done[str(g["id"])] = (g["hg"], g["ag"], bool(red_cards(raw)))
            elif g["status"] in ("PST", "CANC", "ABD", "AWD", "WO"):
                done[str(g["id"])] = None
    for r in rows:
        if r["status"] != "pending" or r["fixture_id"] not in done:
            continue
        d = done[r["fixture_id"]]
        if d is None:
            r["status"] = "void"
            continue
        hg, ag, red = d
        r["score"], r["red_card"], r["status"] = f"{hg}-{ag}", "yes" if red else "no", "settled"
        side = r["side"]
        r["goals"] = hg if side == "home" else ag
        for opt in ("score", "dc", "win"):
            r[f"res_{opt}"] = "won" if poisson.outcome(MARKET[(opt, side)], hg, ag) else "lost"
    _write(SINGLES, rows, S_FIELDS)
    by = {(r["fixture_id"], r["side"]): r for r in rows}
    combos = _read(COMBOS)
    for c in combos:
        if c["status"] != "pending":
            continue
        legs = []
        for leg in (c["leg1"], c["leg2"]):
            fid, side, opt = leg.split(":")
            legs.append((by.get((fid, side)) or {}).get(f"res_{opt}") or ((by.get((fid, side)) or {}).get("status")))
        if any(x in (None, "pending", "") for x in legs):
            continue
        if "void" in legs:
            c["status"], c["result"] = "settled", "void"
        else:
            c["status"], c["result"] = "settled", "won" if all(x == "won" for x in legs) else "lost"
    _write(COMBOS, combos, C_FIELDS)
    log(f"ITSS: settled {len(done)} matches")


def _strategy(rows, pick):
    """pick(row) -> option or None. Flat 1 unit per bet."""
    n = won = 0
    profit = exp = 0.0
    for r in rows:
        opt = pick(r)
        if not opt or not r.get(f"o_{opt}") or not r.get(f"res_{opt}"):
            continue
        o, p = float(r[f"o_{opt}"]), float(r[f"p_{opt}"])
        n += 1
        exp += p * o - 1
        if r[f"res_{opt}"] == "won":
            won += 1
            profit += o - 1
        else:
            profit -= 1
    return {"n": n, "won": won, "hit": round(100 * won / n, 1) if n else None,
            "roi": round(100 * profit / n, 1) if n else None, "exp_roi": round(100 * exp / n, 1) if n else None}


def summary():
    rows = [r for r in _read(SINGLES) if r["status"] == "settled"]
    q = [r for r in rows if r["qualified"] == "yes"]
    strat = {
        "Best value (qualified 5%+)": _strategy(q, lambda r: r["best"]),
        "Team to score (qualified teams)": _strategy(q, lambda r: "score"),
        "Double chance (qualified teams)": _strategy(q, lambda r: "dc"),
        "Straight win (qualified teams)": _strategy(q, lambda r: "win"),
        "Team to score, every team priced": _strategy(rows, lambda r: "score" if r.get("ev_score") not in ("", None) and float(r["ev_score"]) >= 0.05 else None),
        "Our rules' picks (as rules bet them)": _strategy(rows, lambda r: {"1": "win", "2": "win", "1X": "dc", "X2": "dc"}.get(r["rules_bet"])),
    }
    cal = []
    for lo in range(50, 100, 10):
        sel = [r for r in rows if r.get("p_score") and lo / 100 <= float(r["p_score"]) < (lo + 10) / 100]
        if sel:
            cal.append({"band": f"{lo}-{lo + 10}%", "n": len(sel),
                        "pred": round(100 * sum(float(r["p_score"]) for r in sel) / len(sel), 1),
                        "act": round(100 * sum(r["res_score"] == "won" for r in sel) / len(sel), 1)})
    combos = [c for c in _read(COMBOS) if c["status"] == "settled" and c["result"] != "void"]
    cw = sum(c["result"] == "won" for c in combos)
    cp = sum((float(c["odds"]) - 1) if c["result"] == "won" else -1 for c in combos)
    return {"settled_teams": len(rows), "qualified": len(q), "strategies": strat, "calibration": cal,
            "combos": {"n": len(combos), "won": cw, "roi": round(100 * cp / len(combos), 1) if combos else None},
            "pending": sum(1 for r in _read(SINGLES) if r["status"] == "pending" and r["qualified"] == "yes")}


OPT_LABEL = {"score": "to score", "dc": "double chance", "win": "to win"}


def telegram(q, tz, page_url, limit=80):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    s = summary()
    lines = [f"<b>🧪 ITSS paper trades</b> (NO MONEY, test only) · {len(q)} qualified today"]
    for r in q[:limit]:
        ko = datetime.fromisoformat(r["kickoff"]).astimezone(ZoneInfo(tz)).strftime("%a %H:%M")
        opt = r["best"]
        lines.append(f'• <b>{e(r["team"])}</b> {OPT_LABEL[opt]} @{float(r[f"o_{opt}"]):.2f} · model {100 * float(r[f"p_{opt}"]):.0f}% · '
                     f'value +{100 * float(r["best_ev"]):.0f}% · v {e(r["opponent"])} {ko}')
    if len(q) > limit:
        lines.append(f"…and {len(q) - limit} more on the page")
    b = s["strategies"]["Best value (qualified 5%+)"]
    if b["n"]:
        lines.append(f'\nSo far: {b["won"]}/{b["n"]} won, return {b["roi"]:+.1f}% (model expected {b["exp_roi"]:+.1f}%)')
    if page_url:
        lines.append(f'<a href="{page_url}itss.html">ITSS dashboard</a>')
    return "\n".join(lines)


def render(q, tz):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    s = summary()
    def signed(v):
        return "–" if v is None else f"{v:+.1f}%"

    def plain(v):
        return "–" if v is None else f"{v}%"

    strat = "".join(
        f'<tr><td>{e(k)}</td><td>{v["n"]}</td><td>{plain(v["hit"])}</td><td><b>{signed(v["roi"])}</b></td><td>{signed(v["exp_roi"])}</td></tr>'
        for k, v in s["strategies"].items())
    cal = "".join(f'<tr><td>{c["band"]}</td><td>{c["n"]}</td><td>{c["pred"]}%</td><td>{c["act"]}%</td></tr>' for c in s["calibration"]) \
        or '<tr><td colspan="4" class="muted">Nothing settled yet</td></tr>'
    today = "".join(
        f'<tr><td>{datetime.fromisoformat(r["kickoff"]).astimezone(ZoneInfo(tz)).strftime("%a %H:%M")}</td>'
        f'<td><b>{e(r["team"])}</b> v {e(r["opponent"])}<span class="sub">{e(r["country"])} · {e(r["league"])}</span></td>'
        f'<td>{OPT_LABEL[r["best"]]}</td><td>{float(r["o_" + r["best"]]):.2f}</td><td>{100 * float(r["p_" + r["best"]]):.0f}%</td>'
        f'<td>+{100 * float(r["best_ev"]):.0f}%</td></tr>' for r in q) or '<tr><td colspan="6" class="muted">No qualified selections today</td></tr>'
    c = s["combos"]
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ITSS Paper Trading</title><style>
:root{{--bg:#f6f5f1;--card:#fff;--ink:#1b1d1f;--muted:#6b7075;--line:#e3e1da}}
@media (prefers-color-scheme:dark){{:root{{--bg:#121416;--card:#1b1e21;--ink:#ecebe6;--muted:#9aa0a6;--line:#2c3034}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:820px;margin:0 auto;padding:20px 16px 48px}}h1{{margin:0;font-size:24px}}h2{{font-size:17px;margin:26px 0 8px}}.lead,.muted,.sub{{color:var(--muted)}}.sub{{display:block;font-size:12px}}
.box{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:4px 10px;overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:14px}}td,th{{text-align:left;padding:6px;border-bottom:1px solid var(--line);vertical-align:top}}th{{color:var(--muted);font-weight:600}}
</style></head><body><main>
<h1>ITSS Paper Trading</h1><p class="lead">Probability versus price · no real money · {s["settled_teams"]} teams settled · {s["qualified"]} qualified at 5%+ value · {s["pending"]} pending</p>
<h2>Today's qualified selections (best-value option per team)</h2>
<div class="box"><table><tr><th>KO</th><th>Team</th><th>Bet</th><th>Odds</th><th>Model</th><th>Value</th></tr>{today}</table></div>
<h2>Which approach pays? (1 unit per bet, same matches)</h2>
<div class="box"><table><tr><th>Strategy</th><th>Bets</th><th>Hit rate</th><th>Return</th><th>Model expected</th></tr>{strat}</table></div>
<p class="muted" style="font-size:13px">Two-team combinations: {c["n"]} settled, {c["won"]} won, return {"–" if c["roi"] is None else f'{c["roi"]:+.1f}%'}.</p>
<h2>Is the model honest? Team-to-score calibration</h2>
<div class="box"><table><tr><th>Model said</th><th>Teams</th><th>Predicted</th><th>Actually scored</th></tr>{cal}</table></div>
<p class="muted" style="font-size:13px">Rules: odds are the median across bookmakers when the list is made · every team is logged, qualified or not · losers are never removed · review at 100, 300 and 500 qualified selections.</p>
</main></body></html>"""
