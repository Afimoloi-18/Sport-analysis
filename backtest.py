"""Backtest: apply the rulebook to finished matches of past days and measure what actually happened.

Every match is judged only on games played BEFORE its kick-off, exactly like the live run.
Output: data/backtest.json and docs/backtest.html, plus a short Telegram summary.
"""
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from html import escape as e
from zoneinfo import ZoneInfo

from engine import notify, poisson, rules
from engine.api import Api, ApiError, BudgetExceeded, PlanError
from engine.data import Filter, fetch_league_seasons, fetch_red_cards, finished, load_league_types, norm


def res(hg, ag):
    return "H" if hg > ag else "A" if ag > hg else "D"


def hit(bet, r, score=None):
    if bet in ("H0.5", "H1.5", "A0.5", "A1.5"):
        hg, ag = score
        return (hg if bet[0] == "H" else ag) > float(bet[1:])
    return {"1": r == "H", "1X": r in "HD", "X2": r in "AD", "2": r == "A"}[bet]


def main():
    cfg = json.load(open("config.json"))
    R = cfg["rules"]
    tz = cfg["timezone"]
    days_back = int(os.environ.get("BACKTEST_DAYS") or 14)
    end = date.fromisoformat(os.environ.get("RUN_DATE") or datetime.now(ZoneInfo(tz)).date().isoformat())
    api = Api(os.environ["API_FOOTBALL_KEY"], int(os.environ.get("BACKTEST_MAX_CALLS") or 3000), cfg["min_seconds_between_calls"])
    filt = Filter(cfg, load_league_types(api, print))

    matches, league_games, notes = [], {}, []
    try:
        for i in range(days_back, 0, -1):
            d = (end - timedelta(days=i)).isoformat()
            fx = [norm(x) for x in api.get("/fixtures", date=d, timezone=tz)]
            done = [f for f in fx if f["status"] == "FT" and filt.game_ok(f)]
            for f in done:
                lid = f["league_id"]
                if lid not in league_games:
                    try:
                        league_games[lid] = [g for g in finished(fetch_league_seasons(api, lid, f["season"]))
                                             if filt.teams_ok(g["home"], g["away"])]
                    except PlanError:
                        raise
                    except ApiError as ex:
                        league_games[lid] = None
                        print("league fail", lid, ex)
                if not league_games[lid]:
                    continue
                ev = rules.evaluate(f, league_games[lid], R)
                matches.append({"day": d, "f": f, "ev": ev, "r": res(f["hg"], f["ag"]), "games": league_games[lid]})
            print(d, len(done), "matches, calls so far", api.calls, flush=True)
    except (BudgetExceeded, PlanError, ApiError) as ex:
        notes.append(f"Stopped early: {ex}")

    all_matches = list(matches)  # red-card games included: what the bookmaker actually settles
    voided = 0
    try:
        reds = fetch_red_cards(api, [m["f"]["id"] for m in matches])
        kept = [m for m in matches if not reds.get(m["f"]["id"])]
        voided = len(matches) - len(kept)
        matches = kept
    except (BudgetExceeded, PlanError, ApiError) as ex:
        notes.append(f"Red-card check incomplete: {ex}")

    out = analyse(matches)
    out["ruleset_compare"] = ruleset_compare(all_matches, cfg)
    out["variants"] = variants(matches, R)
    if os.environ.get("BACKTEST_FEATURES"):
        dump_side_features(matches, R)
    out["v2_compare"] = v2_compare(matches, R)
    out["v2_markets"] = v2_markets(matches, R)
    out["calibration"] = calibration(matches, cfg)
    out["shrink_test"] = shrink_test(matches, cfg)
    for m in matches:
        m.pop("games", None)
    out["red_void"] = voided
    out.update({"days": days_back, "end": end.isoformat(), "notes": notes, "calls": api.calls})
    os.makedirs("data", exist_ok=True)
    json.dump(out, open("data/backtest.json", "w"), indent=1)
    os.makedirs("docs", exist_ok=True)
    open("docs/backtest.html", "w").write(render(out))
    a = out["picks"]["all"]
    notify.send(
        f"<b>Backtest, last {days_back} days</b>\n{out['n']} matches checked, {a['n']} would have been picks, "
        f"{a['pct']}% won. Picks a day: avg {out['per_day_summary']['avg']}, "
        f"min {out['per_day_summary']['min']}, {out['per_day_summary']['days_under_12']} days under 12.\nFull breakdown: {page_url()}backtest.html", print)


def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "/")
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def rate(items):
    n = len(items)
    w = sum(1 for x in items if x)
    return {"n": n, "won": w, "pct": round(100 * w / n) if n else None}


def analyse(M):
    o = {"n": len(M)}
    picks = [m for m in M if m["ev"]["verdict"]]
    o["picks"] = {"all": rate([hit(m["ev"]["verdict"], m["r"]) for m in picks])}
    for v in ("1", "2", "1X", "X2"):
        o["picks"][v] = rate([hit(v, m["r"]) for m in picks if m["ev"]["verdict"] == v])

    # baselines: what you'd get betting blindly
    o["base"] = {
        "home win (1)": rate([m["r"] == "H" for m in M]),
        "home or draw (1X)": rate([m["r"] in "HD" for m in M]),
        "away or draw (X2)": rate([m["r"] in "AD" for m in M]),
    }

    # side-level table: every team's rule results vs whether that side avoided defeat / won
    sides = []
    for m in M:
        for s in ("home", "away"):
            S = m["ev"][s]
            won = m["r"] == ("H" if s == "home" else "A")
            no_loss = won or m["r"] == "D"
            sides.append({"side": s, "S": S, "won": won, "nl": no_loss})
    o["sides"] = sides_summary(sides)

    # cut groups: would they have landed?
    def grp(name, cond, bet):
        sel = [m for m in M if cond(m)]
        o.setdefault("cuts", {})[name] = {"bet": bet, **rate([hit(bet, m["r"]) for m in sel])}

    H = lambda m: m["ev"]["home"]
    A = lambda m: m["ev"]["away"]
    grp("Away 2/3 + gate (cut by away downgrade)", lambda m: A(m)["gate"]["pass"] and A(m)["score"] == 2 and not m["ev"]["verdict"], "X2")
    grp("Home 3/3 but gate fail", lambda m: not H(m)["gate"]["pass"] and H(m)["score"] == 3 and H(m)["gate"]["games"] >= 5, "1")
    grp("Home 2/3 but gate fail", lambda m: not H(m)["gate"]["pass"] and H(m)["score"] == 2 and H(m)["gate"]["games"] >= 5, "1X")
    grp("Home 1/3 + gate", lambda m: H(m)["gate"]["pass"] and H(m)["score"] == 1, "1X")
    grp("Away 3/3 as straight away win", lambda m: A(m)["gate"]["pass"] and A(m)["score"] == 3, "2")
    grp("Conflict (both sides 2+)", lambda m: m["ev"]["reason"].startswith("Conflict"), "1X")

    # gate thresholds on current picks' logic
    o["gate"] = {}
    for g in (6, 7, 8, 9, 10, 12):
        sel = [m for m in M if m["ev"]["home"]["gate"]["games"] >= 5 and m["ev"]["home"]["gate"]["goals"] >= g and m["ev"]["home"]["score"] >= 2]
        o["gate"][g] = {"home 2+/3 as 1X": rate([hit("1X", m["r"]) for m in sel]),
                        "home 3/3 as 1": rate([hit("1", m["r"]) for m in sel if m["ev"]["home"]["score"] == 3])}

    # picks per day: do we have enough for 4 tickets x 3 legs?
    days = sorted({m["day"] for m in M})
    per = {d: sum(1 for m in picks if m["day"] == d) for d in days}
    o["per_day"] = per
    o["per_day_summary"] = {"min": min(per.values()) if per else 0, "max": max(per.values()) if per else 0,
                            "avg": round(sum(per.values()) / len(per), 1) if per else 0,
                            "days_under_12": sum(1 for v in per.values() if v < 12)}

    # which leagues/countries produced picks and how they did
    by = defaultdict(list)
    for m in picks:
        by[m["f"]["country"]].append(hit(m["ev"]["verdict"], m["r"]))
    o["countries"] = sorted(([k, rate(v)] for k, v in by.items()), key=lambda kv: -kv[1]["n"])[:25]
    o["features"] = [features(m) for m in picks]
    o["pick_list"] = [
        {"day": m["day"], "home": m["f"]["home"], "away": m["f"]["away"], "country": m["f"]["country"],
         "league": m["f"]["league"], "bet": m["ev"]["verdict"], "score": f'{m["f"]["hg"]}-{m["f"]["ag"]}',
         "won": hit(m["ev"]["verdict"], m["r"])}
        for m in sorted(picks, key=lambda m: m["day"])
    ]
    return o


def sides_summary(sides):
    out = {}
    for name, key in (("Common opponents (R1)", "r1"), ("Head to head (R2)", "r2"), ("Form (R3)", "r3")):
        for flag in (True, False):
            for where in ("home", "away"):
                sel = [x for x in sides if x["side"] == where and x["S"]["gate"]["pass"] and x["S"][key] == flag]
                out[f"{name} {'pass' if flag else 'fail'} · {where}"] = {"won": rate([x["won"] for x in sel]),
                                                                          "no_loss": rate([x["nl"] for x in sel])}
    return out


def render(o):
    def pct(r):
        return "–" if r["pct"] is None else f'{r["pct"]}% <span class="n">({r["won"]}/{r["n"]})</span>'

    rows = lambda d: "".join(f"<tr><td>{e(str(k))}</td><td>{pct(v)}</td></tr>" for k, v in d.items())
    picks = "".join(f"<tr><td>{e(k)}</td><td>{pct(v)}</td></tr>" for k, v in o["picks"].items())
    cuts = "".join(f'<tr><td>{e(k)}</td><td>{e(v["bet"])}</td><td>{pct(v)}</td></tr>' for k, v in o["cuts"].items())
    sides = "".join(f'<tr><td>{e(k)}</td><td>{pct(v["won"])}</td><td>{pct(v["no_loss"])}</td></tr>' for k, v in o["sides"].items())
    gate = "".join(f'<tr><td>{g}+ goals</td><td>{pct(v["home 3/3 as 1"])}</td><td>{pct(v["home 2+/3 as 1X"])}</td></tr>' for g, v in o["gate"].items())
    ctry = "".join(f"<tr><td>{e(k)}</td><td>{pct(v)}</td></tr>" for k, v in o["countries"])
    plist = "".join(f'<tr><td>{e(p["day"][5:])}</td><td>{e(p["home"])} v {e(p["away"])}<span class="sub">{e(p["country"])} · {e(p["league"])}</span></td><td>{e(p["bet"])}</td><td>{e(p["score"])}</td><td class="{"w" if p["won"] else "l"}">{"won" if p["won"] else "lost"}</td></tr>' for p in o["pick_list"])
    notes = "".join(f'<p class="note">{e(n)}</p>' for n in o["notes"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Model Backtest</title><style>
:root{{--bg:#f6f5f1;--card:#fff;--ink:#1b1d1f;--muted:#6b7075;--line:#e3e1da;--ok:#1d7a46;--no:#a23b2c}}
@media (prefers-color-scheme:dark){{:root{{--bg:#121416;--card:#1b1e21;--ink:#ecebe6;--muted:#9aa0a6;--line:#2c3034;--ok:#5fcf8c;--no:#f08a78}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:760px;margin:0 auto;padding:20px 16px 48px}}h1{{margin:0;font-size:24px}}h2{{font-size:17px;margin:26px 0 8px}}p.lead{{color:var(--muted);margin:4px 0}}
.box{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:4px 10px;overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:14px}}td,th{{text-align:left;padding:6px;border-bottom:1px solid var(--line);vertical-align:top}}th{{color:var(--muted);font-weight:600}}
.n,.sub{{color:var(--muted);font-size:12px}}.sub{{display:block}}.w{{color:var(--ok);font-weight:700}}.l{{color:var(--no);font-weight:700}}.note{{color:var(--no)}}
</style></head><body><main>
<h1>Model Backtest</h1><p class="lead">Last {o['days']} days to {e(o['end'])} · {o['n']} finished men's pro league matches · each judged only on games before kick-off · {o.get('red_void',0)} red-card matches voided</p>{notes}
<h2>How the picks did</h2><div class="box"><table>{picks}</table></div>
<h2>Picks per day</h2><div class="box"><table><tr><th>Day</th><th>Picks</th></tr>{"".join(f"<tr><td>{e(d)}</td><td>{n}</td></tr>" for d, n in o["per_day"].items())}<tr><td><b>Average</b></td><td><b>{o["per_day_summary"]["avg"]}</b> · {o["per_day_summary"]["days_under_12"]} days under 12</td></tr></table></div>
<h2>Loosening one rule at a time (extra picks it adds)</h2><div class="box"><table><tr><th>Change</th><th>All picks</th><th>Extra picks only</th></tr>{"".join(f'<tr><td>{e(k)}</td><td>{pct(v["picks"])}</td><td>{pct(v["extra"])}</td></tr>' for k, v in o.get("variants", {}).items())}</table></div>
<h2>Poisson model calibration (predicted vs actual)</h2>{"".join(f'<div class="box" style="margin-bottom:10px"><table><tr><th colspan="3">{e(k)} · {v["n"]} matches · skill vs no model {v["skill_pct"]}%</th></tr><tr><th>Band</th><th>Predicted</th><th>Actual</th></tr>' + "".join(f'<tr><td>{bk["range"]} ({bk["n"]})</td><td>{bk["predicted"]}%</td><td>{bk["actual"]}%</td></tr>' for bk in v["buckets"]) + '</table></div>' for k, v in o.get("calibration", {}).items())}
<h2>Live rules vs v4 (red cards counted; unseen = last third of days)</h2><div class="box"><table><tr><th>Rules</th><th>Training</th><th>Unseen</th></tr>{"".join(f'<tr><td>{e(k)}</td><td>{pct(v["train"]["all"])} · {v["train"]["per_day"]}/day</td><td>{pct(v["unseen"]["all"])} · {v["unseen"]["per_day"]}/day</td></tr>' for k, v in o.get("ruleset_compare", {}).items() if k != "split_day")}</table></div>
<h2>Blind-bet baseline (every match)</h2><div class="box"><table>{rows(o['base'])}</table></div>
<h2>What each rule is worth (sides that passed the goals gate)</h2><div class="box"><table><tr><th>Rule</th><th>Side won</th><th>Side didn't lose</th></tr>{sides}</table></div>
<h2>Matches we cut: would they have landed?</h2><div class="box"><table><tr><th>Group</th><th>Bet</th><th>Hit rate</th></tr>{cuts}</table></div>
<h2>Goals gate threshold (home side, 2+/3 rules)</h2><div class="box"><table><tr><th>Gate</th><th>3/3 as 1</th><th>2+/3 as 1X</th></tr>{gate}</table></div>
<h2>Picks by country</h2><div class="box"><table>{ctry}</table></div>
<h2>Every pick</h2><div class="box"><table>{plist}</table></div>
</main></body></html>"""



def _ppg(games, tid, season, before):
    gs = [g for g in games if g["season"] == season and g["date"] < before and tid in (g["home_id"], g["away_id"])]
    if not gs:
        return None, 0
    pts = 0
    for g in gs:
        r = rules.outcome(g, tid)[0]
        pts += 3 if r == "W" else 1 if r == "D" else 0
    return round(pts / len(gs), 2), len(gs)


def features(m):
    f, ev = m["f"], m["ev"]
    b = ev["backed"]
    o = "away" if b == "home" else "home"
    bid, oid = f[f"{b}_id"], f[f"{o}_id"]
    G = m["games"]
    b5 = rules.last_games(G, bid, f["date"], 5)
    o5 = rules.last_games(G, oid, f["date"], 5)
    conc = lambda gs, t: sum(rules.outcome(g, t)[2] for g in gs)
    scored = lambda gs, t: sum(rules.outcome(g, t)[1] for g in gs)
    bp, bn = _ppg(G, bid, f["season"], f["date"])
    op, on = _ppg(G, oid, f["season"], f["date"])
    won = hit(ev["verdict"], m["r"])
    return {
        "day": m["day"], "match": f'{f["home"]} v {f["away"]}', "country": f["country"], "league": f["league"],
        "bet": ev["verdict"], "side": b, "score": f'{f["hg"]}-{f["ag"]}', "result": m["r"], "won": won,
        "rules": ev[b]["score"], "b_goals5": ev[b]["gate"]["goals"], "b_conc5": conc(b5, bid),
        "b_form": ev[b]["form"]["string"], "o_form": ev[o]["form"]["string"],
        "o_goals5": scored(o5, oid), "o_conc5": conc(o5, oid),
        "o_wins5": ev[o]["form"]["w"], "o_losses5": ev[o]["form"]["l"],
        "b_ppg": bp, "o_ppg": op, "ppg_gap": round(bp - op, 2) if bp is not None and op is not None else None,
        "b_games": bn, "common": len(ev["common"]["rows"]), "h2h_n": len(ev["h2h"]["meetings"]),
        "r1": ev[b]["r1"], "r2": ev[b]["r2"], "r3": ev[b]["r3"],
    }



VARIANTS = {
    "Current rules": {},
    "Goals gate 8 (not 10)": {"gate_min_goals": 8},
    "Goals gate 6": {"gate_min_goals": 6},
    "No goals gate": {"gate_min_goals": 0},
    "H2H: 1 meeting enough (must have won it)": {"h2h_min_meetings": 1},
    "H2H 1 meeting + gate 8": {"h2h_min_meetings": 1, "gate_min_goals": 8},
    "Form: 2 wins enough": {"form_min_wins": 2},
    "Form: 2 losses allowed": {"form_max_losses": 2},
    "Common opp.: level is enough": {"common_need_better": 0},
    "Away 2/3 allowed as X2": {"away_allow_two": True},
    "Away defence: 7 conceded allowed": {"away_max_conceded5": 7},
}


def variants(M, R):
    """Loosen one rule at a time; judge the EXTRA picks it would add."""
    base = {}
    for m in M:
        ev = rules.evaluate(m["f"], m["games"], R)
        if ev["verdict"]:
            base[m["f"]["id"]] = ev["verdict"]
    out = {}
    for name, change in VARIANTS.items():
        cfg = dict(R, **change)
        picks, extra = [], []
        for m in M:
            ev = rules.evaluate(m["f"], m["games"], cfg)
            if not ev["verdict"]:
                continue
            h = hit(ev["verdict"], m["r"])
            picks.append(h)
            if m["f"]["id"] not in base:
                extra.append(h)
        out[name] = {"picks": rate(picks), "extra": rate(extra)}
    return out



CAL_MARKETS = ["home_scores", "away_scores", "1X", "X2", "1", "2", "X"]


def calibration(M, cfg):
    """Does the Poisson model's 75% mean 75%? Bucket predictions, compare with what happened."""
    rows = {k: [] for k in CAL_MARKETS}
    for m in M:
        pr = poisson.predict(m["f"], m["games"], cfg.get("rules"))
        if min(pr["xg"]["games"]) < 5:
            continue
        for k in CAL_MARKETS:
            rows[k].append((pr["p"][k], poisson.outcome(k, m["f"]["hg"], m["f"]["ag"])))
    out = {}
    for k, xs in rows.items():
        if not xs:
            continue
        base = sum(o for _, o in xs) / len(xs)
        brier = sum((p - o) ** 2 for p, o in xs) / len(xs)
        brier0 = sum((base - o) ** 2 for _, o in xs) / len(xs)
        buckets = []
        for lo in range(0, 100, 10):
            sel = [(p, o) for p, o in xs if lo / 100 <= p < (lo + 10) / 100]
            if len(sel) >= 15:
                buckets.append({"range": f"{lo}-{lo + 10}%", "n": len(sel),
                                "predicted": round(100 * sum(p for p, _ in sel) / len(sel), 1),
                                "actual": round(100 * sum(o for _, o in sel) / len(sel), 1)})
        out[k] = {"n": len(xs), "base_rate": round(100 * base, 1), "brier": round(brier, 4),
                  "brier_no_model": round(brier0, 4), "skill_pct": round(100 * (1 - brier / brier0), 1), "buckets": buckets}
    return out



def shrink_test(M, cfg):
    """Team-to-score calibration at different pulls towards the league average."""
    out = {}
    for k in (4, 8, 12, 20):
        rc = dict(cfg.get("rules", {}), poisson_shrink=k)
        xs = []
        for m in M:
            pr = poisson.predict(m["f"], m["games"], rc)
            if min(pr["xg"]["games"]) < 5:
                continue
            xs.append((pr["p"]["home_scores"], m["f"]["hg"] > 0))
            xs.append((pr["p"]["away_scores"], m["f"]["ag"] > 0))
        base = sum(o for _, o in xs) / len(xs)
        brier = sum((p - o) ** 2 for p, o in xs) / len(xs)
        b0 = sum((base - o) ** 2 for _, o in xs) / len(xs)
        bands = []
        for lo in (60, 70, 80, 90):
            sel = [(p, o) for p, o in xs if lo / 100 <= p < (lo + 10) / 100]
            if sel:
                bands.append({"band": f"{lo}-{lo + 10}%", "n": len(sel), "pred": round(100 * sum(p for p, _ in sel) / len(sel), 1),
                              "act": round(100 * sum(o for _, o in sel) / len(sel), 1)})
        out[str(k)] = {"skill_pct": round(100 * (1 - brier / b0), 2), "bands": bands}
    return out



def v2_compare(M, R):
    """Current rules vs ruleset v2 on exactly the same matches."""
    out = {}
    for name, fn in (("current", lambda m: rules.evaluate(m["f"], m["games"], R)),
                     ("v2", lambda m: rules.evaluate_v2(m["f"], m["games"], R))):
        picks = []
        for m in M:
            ev = fn(m)
            if ev["verdict"]:
                picks.append((m["f"]["id"], m["day"], ev["verdict"], hit(ev["verdict"], m["r"], (m["f"]["hg"], m["f"]["ag"])), ev.get("ppg_gap")))
        by = {}
        for v in ("1", "2", "1X", "X2", "H0.5", "A0.5"):
            by[v] = rate([p[3] for p in picks if p[2] == v])
        days = sorted({m["day"] for m in M})
        out[name] = {"all": rate([p[3] for p in picks]), "by": by,
                     "per_day": round(len(picks) / max(len(days), 1), 1), "ids": {p[0] for p in picks},
                     "hits": {p[0]: p[3] for p in picks}}
    a, b2 = out["current"], out["v2"]
    only_v2 = [b2["hits"][i] for i in b2["ids"] - a["ids"]]
    only_cur = [a["hits"][i] for i in a["ids"] - b2["ids"]]
    both = [b2["hits"][i] for i in a["ids"] & b2["ids"]]
    for k in ("current", "v2"):
        out[k].pop("ids"); out[k].pop("hits")
    out["overlap"] = {"both": rate(both), "only_v2": rate(only_v2), "only_current": rate(only_cur)}
    return out



def v2_markets(M, R):
    """For every side with 0 or 1 failed checks: how would each bet type have done?
    Grouped by failures, venue and scoring average, so the data picks the bet type."""
    groups = defaultdict(lambda: defaultdict(list))
    for m in M:
        ev = rules.evaluate_v2(m["f"], m["games"], R)
        hg, ag = m["f"]["hg"], m["f"]["ag"]
        for side in ("home", "away"):
            S = ev[side]
            if S["available"] < R.get("v2_min_checks", 4) or S["fails"] > 1:
                continue
            avg = S["gate"]["goals"] or 0
            band = "under 1.8" if avg < 1.8 else "1.8-2.4" if avg <= 2.4 else "over 2.4"
            gf, ga = (hg, ag) if side == "home" else (ag, hg)
            key = f'{S["fails"]} fail · {side} · avg {band}'
            g = groups[key]
            g["win"].append(gf > ga)
            g["double chance"].append(gf >= ga)
            g["team over 0.5"].append(gf >= 1)
            g["team over 1.5"].append(gf >= 2)
    return {k: {mk: rate(v) for mk, v in g.items()} for k, g in sorted(groups.items())}



def dump_side_features(M, R):
    """Every side of every match with every old (v1) and new (v2) check, plus the result.
    Used offline to find which checks actually predict outcomes."""
    rows = []
    for m in M:
        f, G = m["f"], m["games"]
        e1 = rules.evaluate(f, G, R)
        e2 = rules.evaluate_v2(f, G, R)
        for side in ("home", "away"):
            opp = "away" if side == "home" else "home"
            s1, s2, o2 = e1[side], e2[side], e2[opp]
            ck = {c[0]: c[1] for c in s2["checks"]}
            gap = e2.get("ppg_gap")
            gf, ga = (f["hg"], f["ag"]) if side == "home" else (f["ag"], f["hg"])
            tr = s2.get("table") or {}
            rows.append({
                "day": m["day"], "fid": f["id"], "side": side, "league": f["league_id"],
                "v1_gate": s1["gate"]["pass"], "v1_goals5": s1["gate"]["goals"], "v1_r1": s1["r1"], "v1_r2": s1["r2"],
                "v1_r3": s1["r3"], "v1_score": s1["score"], "conc5": s1.get("conceded5"),
                "v1_verdict": e1["verdict"] if e1["backed"] == side else None,
                "avg": s2["gate"]["goals"], "form3": ck.get("Form"), "table": ck.get("Table"), "higher": ck.get("Higher"),
                "h2h": ck.get("H2H"), "common": ck.get("Common opp."), "v2_fails": s2["fails"], "v2_avail": s2["available"],
                "v2_verdict": e2["verdict"] if e2["backed"] == side else None,
                "pos": tr.get("pos"), "n": tr.get("n"), "edge": (gap if side == "home" else -gap) if gap is not None else None,
                "opp_avg": o2["gate"]["goals"], "opp_form3": {c[0]: c[1] for c in o2["checks"]}.get("Form"),
                "gf": gf, "ga": ga,
            })
    with open("data/side_features.json", "w") as fh:
        json.dump(rows, fh)



def ruleset_compare(M, cfg):
    """Live rules (v1) vs v4 on the same matches, red cards counted (real money).
    Earliest two-thirds of days = training period, last third = unseen test period."""
    R = cfg["rules"]
    days = sorted({m["day"] for m in M})
    cut = days[(2 * len(days)) // 3] if len(days) >= 3 else days[-1]
    profiles = {"v1 (live)": dict(R), "v4": dict(R, **cfg.get("v4", {}))}
    out = {"split_day": cut}
    for name, rc in profiles.items():
        res = {}
        for period, sel in (("train", [m for m in M if m["day"] < cut]), ("unseen", [m for m in M if m["day"] >= cut])):
            picks = []
            for m in sel:
                ev = rules.evaluate(m["f"], m["games"], rc)
                if ev["verdict"]:
                    picks.append((ev["verdict"], hit(ev["verdict"], m["r"], (m["f"]["hg"], m["f"]["ag"]))))
            nd = max(len({m["day"] for m in sel}), 1)
            by = {v: rate([h for vv, h in picks if vv == v]) for v in ("1", "2", "1X", "X2")}
            res[period] = {"all": rate([h for _, h in picks]), "per_day": round(len(picks) / nd, 1), "by": by}
        out[name] = res
    return out


if __name__ == "__main__":
    sys.exit(main())
