"""Print the odds feed's market (bet) names and sample values, so the ITSS parser uses the real names."""
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from engine.api import Api

api = Api(os.environ["API_FOOTBALL_KEY"], 5, 1)
day = datetime.now(ZoneInfo("Africa/Johannesburg")).date().isoformat()
resp = api.get("/odds", date=day)
seen = {}
for item in resp[:5]:
    for bk in item.get("bookmakers", []):
        for bet in bk.get("bets", []):
            seen.setdefault((bet["id"], bet["name"]), set()).update(v["value"] for v in bet["values"][:6])
for (i, n), vals in sorted(seen.items()):
    print(f"{i:4d} | {n} | {sorted(map(str, vals))[:6]}")
print("bookmakers:", sorted({bk["name"] for it in resp[:5] for bk in it.get("bookmakers", [])}))
