"""示例一：本地多色带接力。

一面 6x1 长墙，红带(0..2)与绿带(3..5)在转角 (2,0)-(3,0) 用配置的
替代衔接带(窗 90 分钟)。两班组按排程领作业段接力罩染：
底色 -> 红带 -> 绿带，全部据实回报并拿回执。
"""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mural.server import serve  # noqa: E402

httpd = serve(os.path.join(tempfile.mkdtemp(), "relay.db"), "127.0.0.1", 0)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def call(method, path, body=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, status, obj):
    print(f"\n== {title} -> HTTP {status}")
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---- 配置：颜材两版本(干燥条件变化只影响未刷层)、班次、墙面、计划层、色带
s, red = call("POST", "/materials", {"name": "朱砂"})
s, green = call("POST", "/materials", {"name": "石绿"})
RED, GREEN = red["material_id"], green["material_id"]
call("POST", f"/materials/{RED}/versions",
     {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
call("POST", f"/materials/{GREEN}/versions",
     {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
call("POST", "/shifts", {"name": "早班"})
call("POST", "/shifts/1/versions", {"valid_from": 0, "start_min": 480, "end_min": 960})
call("POST", "/wall/init", {"width": 6, "height": 1})

layer_id = {}
for x in range(6):
    mat = [RED] if x < 3 else [GREEN]
    s, r = call("POST", "/layers",
                {"x": x, "y": 0, "label": "base", "seq": 0,
                 "materials": [RED, GREEN], "est_minutes": 20})
    layer_id[("base", x)] = r["layer_id"]
    s, r = call("POST", "/layers",
                {"x": x, "y": 0, "label": "color", "seq": 1,
                 "materials": mat, "est_minutes": 30})
    layer_id[("color", x)] = r["layer_id"]

s, b1 = call("POST", "/bands", {"name": "红带", "color": "red", "layer_label": "color",
                                "cells": [[0, 0], [1, 0], [2, 0]]})
s, b2 = call("POST", "/bands", {"name": "绿带", "color": "green", "layer_label": "color",
                                "cells": [[3, 0], [4, 0], [5, 0]]})
call("POST", "/band-links", {"band_a": b1["band_id"], "band_b": b2["band_id"],
                             "cell_a": [2, 0], "cell_b": [3, 0], "window_override": 90})

# ---- 排程：班次/工时/单次可刷范围/预约完成上限
s, sched = call("POST", "/schedule",
                {"now": 480, "deadline": 960, "shift_ids": [1], "max_cells": 3})
show("排程(一串可完整执行的作业段)", s, sched)
assert sched["ok"]

# ---- 工长按区发段，班组领单
segs = {}
for seg in sched["segments"]:
    zone = "东段" if seg["cells"][0][0] < 3 else "西段"
    s, r = call("POST", "/segments",
                {"zone": zone, "cells": seg["cells"], "labels": [seg["label"]]})
    segs[(seg["label"], seg["cells"][0][0])] = r["segment_id"]

crewA, crewB = "甲班", "乙班"
for key, sid in segs.items():
    crew = crewA if key[1] < 3 else crewB
    s, r = call("POST", f"/segments/{sid}/claim", {"crew": crew, "now": 480})
    show(f"{crew} 领单 segment={sid}", s, r)

# ---- 实际回报：底色(两班并行) -> 红带 -> 绿带接力
for x in range(6):
    crew = crewA if x < 3 else crewB
    mat = RED if x < 3 else GREEN
    s, r = call("POST", f"/layers/{layer_id[('base', x)]}/report",
                {"crew": crew, "start": 480, "end": 500, "material_id": mat})
    assert s == 200, r
print("\n底色 6 格已据实存档(480-500)，回执已持久化")

for x in range(3):  # 红带：距底色 30 分钟，满足覆涂窗
    s, r = call("POST", f"/layers/{layer_id[('color', x)]}/report",
                {"crew": crewA, "start": 530, "end": 560, "material_id": RED})
    show(f"红带 x={x} 回报", s, r)

for i, x in enumerate(range(3, 6)):  # 绿带接力：转角衔接窗 90，带内窗 40
    start = 545 + i * 5
    s, r = call("POST", f"/layers/{layer_id[('color', x)]}/report",
                {"crew": crewB, "start": start, "end": start + 30, "material_id": GREEN})
    show(f"绿带 x={x} 回报(转角替代衔接窗 90)", s, r)

s, state = call("GET", "/wall/state")
done = sum(1 for l in state["layers"] if l["status"] == "done")
print(f"\n完工层数 {done}/{len(state['layers'])}；示例一完成")
