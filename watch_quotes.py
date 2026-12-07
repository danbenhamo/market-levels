"""Quick live quotes for the market watcher: NQ, ES futures and VIX from Yahoo chart API (5-minute bars)."""
import json,urllib.request
for s,n in [("NQ%3DF","NQ"),("ES%3DF","ES"),("%5EVIX","VIX")]:
    r=urllib.request.Request(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=5m&range=1d",headers={"User-Agent":"Mozilla/5.0"})
    d=json.load(urllib.request.urlopen(r,timeout=20))["chart"]["result"][0];m=d["meta"];c=[x for x in d["indicators"]["quote"][0]["close"] if x]
    p=m["regularMarketPrice"];pc=m["chartPreviousClose"]
    print(n,"price",round(p,2),"prev_close",pc,"chg%",round((p/pc-1)*100,2),"15m_ago",round(c[-4],2) if len(c)>3 else None,"day_hi",round(max(c),2),"day_lo",round(min(c),2))
