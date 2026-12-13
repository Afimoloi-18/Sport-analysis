"""Settle pending picks now (won / lost / void) without producing a new shortlist."""
import json
import os
from html import escape

from engine import itss, ledger, notify
from engine.api import Api

cfg = json.load(open("config.json"))
api = Api(os.environ["API_FOOTBALL_KEY"], 200, cfg["min_seconds_between_calls"])
rows = ledger.settle(api, ledger.read(), print)
ledger.write(rows)
itss.settle(api, print)
day = os.environ.get("RUN_DATE") or ""
sel = [r for r in rows if not day or r["date"] == day]
won = sum(r["result"] == "won" for r in sel)
lost = sum(r["result"] == "lost" for r in sel)
lines = [f"<b>Results {escape(day) or 'all'}</b>: {won} won, {lost} lost"]
for r in sel:
    mark = {"won": "✅", "lost": "❌", "pending": "⏳"}.get(r["result"], "➖")
    lines.append(f'{mark} {escape(r["verdict"])} {escape(r["home"])} v {escape(r["away"])} {escape(r["score"])}')
notify.send("\n".join(lines), print)
print("\n".join(lines))
