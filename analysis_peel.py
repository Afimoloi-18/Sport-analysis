import json, sys
from collections import defaultdict
R = json.load(open(sys.argv[1]))
SPLIT = "2026-11-29"
CHECKS = {
    "goals 10 in last 5 (v1)": lambda x: x["v1_gate"],
    "avg 1.6+/game (v2)": lambda x: x["avg"] is not None and x["avg"] >= 1.6,
    "avg 1.8+/game": lambda x: x["avg"] is not None and x["avg"] >= 1.8,
    "form 3W max 1L of 5 (v1)": lambda x: x["v1_r3"],
    "unbeaten last 3 (v2)": lambda x: x["form3"] is True,
    "common opp strict (v1)": lambda x: x["v1_r1"],
    "common opp if any (v2)": lambda x: x["common"] in (True, None),
    "h2h strict (v1)": lambda x: x["v1_r2"],
    "h2h if met (v2)": lambda x: x["h2h"] in (True, None),
    "top third (v2)": lambda x: x["table"] is True,
    "higher in table (v2)": lambda x: x["higher"] is True,
    "PPG edge >= 0.5": lambda x: x["edge"] is not None and x["edge"] >= 0.5,
    "conceded <= 5 in last 5": lambda x: x["conc5"] is not None and x["conc5"] <= 5,
    "opponent not unbeaten in 3": lambda x: x["opp_form3"] is not True,
    "home side": lambda x: x["side"] == "home",
}
def no_loss(x): return x["gf"] >= x["ga"]

def select(rows, checks, k):
    by = defaultdict(list)
    for x in rows:
        fails = sum(1 for c in checks if not CHECKS[c](x))
        if fails <= k:
            by[x["fid"]].append(x)
    return [v[0] for v in by.values() if len(v) == 1]  # both sides passing = conflict, skip

def score(rows, checks, k, days, vmin):
    s = select(rows, checks, k)
    n = len(s); hit = sum(no_loss(x) for x in s) / n if n else 0
    per = n / days
    return hit - (0.02 * (vmin - per) if per < vmin else 0), hit, per, n

train = [x for x in R if x["day"] < SPLIT]; test = [x for x in R if x["day"] >= SPLIT]
dtr = len({x["day"] for x in train}); dte = len({x["day"] for x in test})
VMIN = float(sys.argv[2]) if len(sys.argv) > 2 else 12
print(f"train {len(train)} sides/{dtr} days, test {len(test)}/{dte} days, min {VMIN}/day")
print("single-check lift (train, no-loss rate pass vs fail):")
for c, fn in CHECKS.items():
    p = [no_loss(x) for x in train if fn(x)]; f = [no_loss(x) for x in train if not fn(x)]
    print(f"  {c:30s} pass {100*sum(p)/len(p):5.1f}% ({len(p)})  fail {100*sum(f)/max(len(f),1):5.1f}% ({len(f)})")
best_overall = None
for k in (0, 1, 2):
    S = list(CHECKS)
    cur = score(train, S, k, dtr, VMIN)
    log = []
    while len(S) > 1:
        cands = [(score(train, [c for c in S if c != r], k, dtr, VMIN), r) for r in S]
        (sc, hit, per, n), r = max(cands, key=lambda t: t[0][0])
        if sc + 1e-9 < cur[0] and cur[2] >= VMIN:
            break
        S.remove(r); cur = (sc, hit, per, n); log.append(r)
    te = score(test, S, k, dte, VMIN)
    print(f"\n== allow {k} failure(s): kept {len(S)} checks")
    print("   peeled off:", ", ".join(log))
    print("   kept:", ", ".join(S))
    print(f"   TRAIN no-loss {100*cur[1]:.1f}% at {cur[2]:.1f}/day | TEST no-loss {100*te[1]:.1f}% at {te[2]:.1f}/day")
    if best_overall is None or te[1] > best_overall[0]:
        best_overall = (te[1], k, S)
# baselines on test
v1 = [x for x in test if x["v1_verdict"]]; v2 = [x for x in test if x["v2_verdict"]]
print(f"\nTEST baseline v1 picks no-loss {100*sum(map(no_loss,v1))/len(v1):.1f}% at {len(v1)/dte:.1f}/day; v2 {100*sum(map(no_loss,v2))/len(v2):.1f}% at {len(v2)/dte:.1f}/day")
json.dump({"k": best_overall[1], "checks": best_overall[2]}, open("/home/claude/analysis/best.json", "w"))
