"""示例二：迟到重排 + 补报修正 + 冲突/缺失展示。

- 底色实际迟到，系统据实际时间给出可行续接；
- 非原回报人提交修正被拒(403)，原回报人修正成功并重新核对未来作业；
- 色带完工差超窗 -> 409 指出哪一处冲突；
- 预约完成上限过紧 -> 不声称完成，列出缺失的层；
- 接续过期 -> 只能得到待处置(stale)结果。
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

httpd = serve(os.path.join(tempfile.mkdtemp(), "late.db"), "127.0.0.1", 0)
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


call("POST", "/materials", {"name": "朱砂"})
call("POST", "/materials/1/versions",
     {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
call("POST", "/shifts", {"name": "早班"})
call("POST", "/shifts/1/versions", {"valid_from": 0, "start_min": 480, "end_min": 960})
call("POST", "/wall/init", {"width": 4, "height": 1})
lid = {}
for x in range(4):
    _, r = call("POST", "/layers", {"x": x, "y": 0, "label": "base", "seq": 0,
                                    "materials": [1], "est_minutes": 20})
    lid[("base", x)] = r["layer_id"]
    _, r = call("POST", "/layers", {"x": x, "y": 0, "label": "color", "seq": 1,
                                    "materials": [1], "est_minutes": 30})
    lid[("color", x)] = r["layer_id"]
call("POST", "/bands", {"name": "红带", "color": "red", "layer_label": "color",
                        "cells": [[0, 0], [1, 0], [2, 0], [3, 0]]})

s, sched = call("POST", "/schedule",
                {"now": 480, "deadline": 960, "shift_ids": [1], "max_cells": 2})
show("初始排程", s, sched)

# 甲班领底色段，但实际迟到：计划 480-500，实际 520-560
_, seg = call("POST", "/segments",
              {"zone": "全段", "cells": [[x, 0] for x in range(4)], "labels": ["base"]})
s, r = call("POST", f"/segments/{seg['segment_id']}/claim", {"crew": "甲班", "now": 480})
show("甲班领底色段", s, r)
report_ids = {}
for x in range(4):
    s, r = call("POST", f"/layers/{lid[('base', x)]}/report",
                {"crew": "甲班", "start": 520, "end": 560, "material_id": 1})
    assert s == 200, r
    report_ids[x] = r["report_id"]
print("\n底色实际 520-560(迟到 40 分钟)，已据实存档")

# 迟到后的可行续接：已刷层不动，只重排未刷层
s, cont = call("POST", "/schedule",
               {"now": 560, "deadline": 960, "shift_ids": [1], "max_cells": 2})
show("迟到后的可行续接", s, cont)

# 非原回报人提交修正 -> 403
s, r = call("POST", f"/reports/{report_ids[0]}/correction",
            {"crew": "乙班", "start": 520, "end": 550})
show("乙班(非原回报人)提交修正", s, r)

# 原回报人修正 -> 200，并据订正后的实际时间重新核对未来作业
s, r = call("POST", f"/reports/{report_ids[0]}/correction",
            {"crew": "甲班", "start": 520, "end": 550})
show("甲班(原回报人)提交修正", s, r)

# 色带冲突展示：x0 完工 590，x1 完工 700，差 110 > 窗 40 -> 409
s, r = call("POST", f"/layers/{lid[('color', 0)]}/report",
            {"crew": "甲班", "start": 580, "end": 590, "material_id": 1})
show("色层 x=0 回报", s, r)
s, r = call("POST", f"/layers/{lid[('color', 1)]}/report",
            {"crew": "甲班", "start": 690, "end": 700, "material_id": 1})
show("色层 x=1 回报(完工差 110 > 窗 40)", s, r)

# 接续过期：x2/x3 色层段的覆涂窗(底色 560 + max 240 = 800)过后再领单
_, seg2 = call("POST", "/segments",
               {"zone": "西段", "cells": [[2, 0], [3, 0]], "labels": ["color"]})
s, r = call("POST", f"/segments/{seg2['segment_id']}/claim",
            {"crew": "乙班", "now": 850})
show("乙班在 850 分领已过期的接续段", s, r)

# 预约完成上限过紧 -> 不声称完成，列出缺失的层
s, r = call("POST", "/schedule",
            {"now": 560, "deadline": 570, "shift_ids": [1], "max_cells": 2})
show("上限 570 的排程(不可完整执行)", s, r)

print("\n示例二完成")
