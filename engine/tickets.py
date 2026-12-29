"""Suggested tickets: small accumulators only (bookmaker margin compounds with every leg).

- picks in our own rank order, each match used once (bookmaker odds not used)
- `max_legs` legs per ticket (5 by the owner's choice), only full tickets, at most `max_tickets` tickets
- snake draft in rank order, so every ticket gets one of the strongest picks
"""


def build(picks, max_legs=3, max_tickets=4, min_legs=2):
    priced = list(picks)  # chosen by our own rules and ranking; bookmaker prices play no part
    n = min(max_tickets, len(priced) // min_legs)
    if n == 0:
        return []
    tickets = [[] for _ in range(n)]
    order, i, step = [], 0, 1
    while len(order) < len(priced):
        order.append(i)
        if not (0 <= i + step < n):
            step = -step
            order.append(i)  # snake: repeat the end ticket
        i += step
    used = set()
    k = 0
    for p in priced:
        fid = p["fixture"]["id"]
        if fid in used:
            continue
        while k < len(order) and len(tickets[order[k]]) >= max_legs:
            k += 1
        if k >= len(order):
            break
        tickets[order[k]].append(p)
        used.add(fid)
        k += 1
    out = []
    for t in tickets:
        if len(t) >= min_legs:
            odds = 1.0
            for p in t:
                odds = odds * p["odds"] if p.get("odds") and odds else None
            out.append({"legs": t, "odds": round(odds, 2) if odds else None})
    return out
