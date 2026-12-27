"""12/10 16시 빈 칸을 앞뒤 수집(09:50, 19:10) 시간 비율로 채운다. fill_anomalies(11/10 집계 오류 때 쓴 방법) 그대로."""
import os, sys
sys.path.insert(0, "scripts")
import collect as co
T = "2026-12-10T16:50:00+09:00"
for cat in sorted(os.listdir("data/monthly")):
    p = f"data/monthly/{cat}/2026-12.json"
    m = co.read_json(p, None)
    if any(s["t"][:13] in ("2026-12-10T16", "2026-12-10T17") for s in m["snaps"]):
        print(cat, "이미 있음"); continue
    m["snaps"].append({"t": T, "agg": "20261210160000", "rows": [], "anomaly": True})
    m["snaps"].sort(key=lambda s: s["t"])
    for line in co.fill_anomalies(m):
        print(cat, line)
    co.write_json(p, m)
co.rebuild_index("data")
