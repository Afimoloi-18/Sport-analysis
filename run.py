"""Daily run: settle yesterday's picks, find today's fixtures, apply the rulebook, publish."""
import json
import os
import sys
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from engine import itss, ledger, notify, odds, report, rules, tickets
from engine.api import Api, ApiError, BudgetExceeded, PlanError
from engine.data import Filter, fetch_league_seasons, fetch_standings, fetch_team_previous, fetch_team_season, finished, load_league_types, norm


def main():
    global SHOW_ODDS
    with open("config.json") as fh:
        cfg = json.load(fh)
    SHOW_ODDS = cfg.get("odds_in_messages", False)
    tz = cfg["timezone"]
    day = os.environ.get("RUN_DATE") or datetime.now(ZoneInfo(tz)).date().isoformat()
    notes, lines = [], []

    def log(msg):
        print(msg, flush=True)
        lines.append(msg)

    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and os.path.exists(f"data/picks/{day}.json"):
        print(f"List for {day} already exists; scheduled run skipped so it is not overwritten")
        return 0

    picks, cuts, checked, excluded = [], [], 0, 0
    evaluated, itss_q, standings_cache = [], None, {}
    rows = ledger.read()
    key = os.environ.get("API_FOOTBALL_KEY")

    if not key:
        notes.append("No API key found. Add the API_FOOTBALL_KEY secret in the repo settings.")
    else:
        api = Api(key, cfg["max_api_calls"], cfg["min_seconds_between_calls"])
        try:
            rows = ledger.settle(api, rows, log)
            itss.settle(api, log)
            league_types = load_league_types(api, log)
            filt = Filter(cfg, league_types)

            league_games, extras, cup_hist, skipped = {}, {}, {}, 0
            d0 = date.fromisoformat(day)
            batch = d0.weekday() == 0 and cfg.get("monday_span_days", 5) > 1  # Monday: whole working week
            if batch:
                days = [(d0 + timedelta(days=i)).isoformat() for i in range(cfg["monday_span_days"])]
                log(f"Monday batch: {days[0]} to {days[-1]}")
            else:
                days = [day] + [(d0 + timedelta(days=i)).isoformat() for i in range(1, cfg.get("top_up_days", 1) + 1)]
            for i, d in enumerate(days):
                if not batch and i > 0 and len(picks) >= cfg.get("min_picks", 12):
                    break
                if not batch and i > 0:
                    log(f"Only {len(picks)} picks, topping up with {d}")
                fixtures = [norm(x) for x in api.get("/fixtures", date=d, timezone=tz)]
                upcoming = [f for f in fixtures if f["status"] == "NS"]
                eligible = [f for f in upcoming if filt.fixture_ok(f)]
                excluded += len(upcoming) - len(eligible)
                log(f"{d}: {len(fixtures)} fixtures, {len(upcoming)} not started, {len(eligible)} in pro leagues and cups")

                groups = {}
                for f in eligible:
                    groups.setdefault((f["league_id"], f["season"]), []).append(f)
                for (lid, season), fx in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                    if lid in league_games:
                        continue
                    if filt.is_cup(lid):
                        league_games[lid] = []  # cup: judged on each team's own league games (below)
                        continue
                    if api.left() < 2:
                        skipped += len(fx)
                        continue
                    try:
                        games = finished(fetch_league_seasons(api, lid, season))
                        league_games[lid] = [g for g in games if filt.teams_ok(g["home"], g["away"])]
                    except PlanError:
                        raise
                    except ApiError as ex:
                        log(f"League {lid} failed: {ex}")
                        skipped += len(fx)

                # Promoted/relegated teams: top up last season's games from their old league.
                ready = [f for f in eligible if f["league_id"] in league_games]
                for f in ready:
                    pool = league_games[f["league_id"]]
                    cup = filt.is_cup(f["league_id"])
                    for tid in (f["home_id"], f["away_id"]):
                        if cup and tid not in cup_hist and api.left() >= 2:
                            try:  # this + last season of the team's LEAGUE games, whatever league it plays in
                                gs = fetch_team_season(api, tid, f["season"]) + fetch_team_previous(api, tid, f["season"])
                                cup_hist[tid] = [g for g in finished(gs) if filt.game_ok(g)]
                            except PlanError:
                                raise
                            except ApiError as ex:
                                log(f"Team {tid} history failed: {ex}")
                                cup_hist[tid] = []
                            continue
                        if cup or tid in extras or api.left() < 1:
                            continue
                        if len(rules.last_games(pool, tid, f["date"], cfg["rules"]["common_last_n"])) < cfg["rules"]["common_last_n"]:
                            try:
                                extras[tid] = [g for g in finished(fetch_team_previous(api, tid, f["season"])) if filt.game_ok(g)]
                            except PlanError:
                                raise
                            except ApiError as ex:
                                log(f"Team {tid} history failed: {ex}")
                                extras[tid] = []

                day_picks = []
                for f in ready:
                    merged = {g["id"]: g for g in league_games[f["league_id"]]}
                    for tid in (f["home_id"], f["away_id"]):
                        for g in extras.get(tid, []) + cup_hist.get(tid, []):
                            merged[g["id"]] = g
                    pool = list(merged.values())
                    rc = dict(cfg["rules"], ruleset=cfg.get("ruleset", "v1"))
                    if rc["ruleset"] == "v4":
                        rc.update(cfg.get("v4", {}))
                    kw = {}
                    if rc["ruleset"] == "v2" and filt.is_cup(f["league_id"]):
                        kw = cup_tables(api, f, cup_hist, standings_cache, log)
                    ev = rules.evaluate_any(f, pool, rc, **kw)
                    evaluated.append((f, pool, ev))
                    checked += 1
                    item = {"fixture": f, "eval": ev, "day_index": i}
                    (day_picks if ev["verdict"] else cuts).append(item)
                day_picks.sort(key=rules.rank_key)
                picks += day_picks

            for p in picks:  # odds so we can measure return, not just hit rate
                if api.left() < 1:
                    break
                try:
                    p["odds"], p["bookmaker"] = odds.pick_odds(api, p["fixture"]["id"], p["eval"]["verdict"])
                except BudgetExceeded:
                    break

            # v4: only bet what can be priced (the minimum-odds check cannot run without a price)
            if cfg.get("ruleset") == "v4" and cfg.get("v4", {}).get("require_odds"):
                unpriced = [p for p in picks if not p.get("odds")]
                for p in unpriced:
                    p["eval"]["reason"] = "No odds available yet"
                    cuts.append(p)
                picks = [p for p in picks if p.get("odds")]

            # drop picks the bookmakers price too short to be worth a leg
            min_odds = cfg.get("min_odds", 0)
            low = [p for p in picks if p.get("odds") and p["odds"] < min_odds]
            for p in low:
                p["eval"]["reason"] = f'Odds too low (@{p["odds"]:.2f}, minimum {min_odds:.2f})'
                p["eval"]["verdict_was"] = p["eval"]["verdict"]
                cuts.append(p)
            picks = [p for p in picks if p not in low]
            if low:
                log(f"{len(low)} picks dropped for odds under {min_odds}")

            if cfg.get("itss_enabled", True):  # paper trading: probability versus price
                itss_q = itss.run(api, evaluated, day, cfg, log)

            if skipped:
                notes.append(f"{skipped} matches not checked: daily data allowance reached. Biggest leagues were checked first.")
        except PlanError as ex:
            notes.append(f"The data provider refused the request: {ex}. The free plan may not cover this; see README.")
        except BudgetExceeded as ex:
            notes.append(f"Stopped early: {ex}.")
        except ApiError as ex:
            notes.append(f"Data error: {ex}")
        log(f"API calls used: {api.calls}" + (f", provider says {api.remaining} left today" if api.remaining is not None else ""))

    picks.sort(key=lambda p: (p.get("day_index", 0), rules.rank_key(p)))
    cuts.sort(key=lambda c: c["fixture"]["date"])
    rows = ledger.add_picks(rows, picks, day)
    ledger.write(rows)
    st = ledger.stats(rows)

    os.makedirs("data/picks", exist_ok=True)
    with open(f"data/picks/{day}.json", "w") as fh:
        json.dump({"day": day, "picks": picks, "cuts": cuts, "notes": notes, "log": lines}, fh, indent=1, default=str)

    summary = [f"{len(picks)} picks", f"{checked} matches checked", f"{excluded} excluded (youth, amateur, friendlies)"]
    recent = sorted(rows, key=lambda r: r["kickoff"], reverse=True)[:30]
    html = report.render(day, tz, picks, cuts, st, recent, notes, summary)
    os.makedirs("docs/archive", exist_ok=True)
    for path in ("docs/index.html", f"docs/archive/{day}.html"):
        with open(path, "w") as fh:
            fh.write(html)
    open("docs/.nojekyll", "w").close()

    legs = cfg.get("ticket_legs", 5)
    tix = tickets.build(picks, legs, cfg.get("ticket_max", 4), min_legs=legs) if cfg.get("tickets", True) else []
    if not os.environ.get("ITSS_ONLY"):
        notify.send(telegram_text(day, tz, picks, st, notes, checked) + ticket_text(tix, tz), log)
    if itss_q is not None:
        with open("docs/itss.html", "w") as fh:
            fh.write(itss.render(itss_q, tz))
        notify.send(itss.telegram(itss_q, tz, page_url()), log)
    return 0


def cup_tables(api, f, cup_hist, cache, log):
    """Cup tie: each team's own league table and league id (bigger league = lower id, a heuristic)."""
    from collections import Counter
    tables, team_league = {}, {}
    for tid in (f["home_id"], f["away_id"]):
        games = [g for g in cup_hist.get(tid, []) if g["season"] == f["season"]] or cup_hist.get(tid, [])
        if not games:
            continue
        lid, season = Counter((g["league_id"], g["season"]) for g in games).most_common(1)[0][0]
        team_league[tid] = lid
        if (lid, season) not in cache and api.left() > 60:
            try:
                cache[(lid, season)] = fetch_standings(api, lid, season)
            except ApiError as ex:
                log(f"Standings {lid} failed: {ex}")
                cache[(lid, season)] = {}
        if tid in cache.get((lid, season), {}):
            tables[tid] = cache[(lid, season)][tid]
    return {"tables": tables, "team_league": team_league}


SHOW_ODDS = False  # set from config in main(); odds are never used to choose picks


def ticket_text(tix, tz):
    if not tix:
        return ""
    out = [f"\n<b>🎟 Suggested tickets</b> ({len(tix[0]['legs'])} legs each, equal stakes, never two legs from one match)"]
    for i, t in enumerate(tix, 1):
        legs = " + ".join(f'{escape(p["fixture"]["home"] if p["eval"]["backed"] == "home" else p["fixture"]["away"])} {p["eval"]["verdict"]}' for p in t["legs"])
        out.append(f"{i}. {legs}")
    return "\n".join(out)


def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def telegram_text(day, tz, picks, st, notes, checked):
    d = datetime.fromisoformat(day).strftime("%a %d %b")
    out = [f"<b>⚽ Shortlist {d}</b>"]
    if picks:
        for i, p in enumerate(picks, 1):
            f, ev = p["fixture"], p["eval"]
            ko = datetime.fromisoformat(f["date"]).astimezone(ZoneInfo(tz)).strftime("%a %H:%M")
            h, a = escape(f["home"]), escape(f["away"])
            if ev["backed"] == "home":
                h = f"<b>{h}</b>"
            else:
                a = f"<b>{a}</b>"
            od = f' @{p["odds"]:.2f}' if p.get("odds") and SHOW_ODDS else ""
            out.append(f'{i}. <b>{ev["verdict"]}</b>{od} · {h} v {a} · {ko} · {escape(f["country"])} ({ev[ev["backed"]]["score"]}/3)')
    else:
        out.append(f"No match passed the rules today ({checked} checked).")
    a = st["all"]
    if a["settled"]:
        roi = f' · return {st["roi"]:+.0f}%' if st.get("roi") is not None and SHOW_ODDS else ""
        out.append(f'\nTrack record: {a["won"]}/{a["settled"]} ({a["pct"]}%){roi} · home {st["home"]["won"]}/{st["home"]["settled"]} · away {st["away"]["won"]}/{st["away"]["settled"]}')
    for n in notes:
        out.append(f"⚠️ {escape(n)}")
    url = page_url()
    if url:
        out.append(f'\n<a href="{url}">Full report with the evidence</a>')
    return "\n".join(out)


if __name__ == "__main__":
    sys.exit(main())
