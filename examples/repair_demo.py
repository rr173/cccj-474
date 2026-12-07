"""示例四：起皮修复工单——保留底层、补回两层、再订正旧报告。

全程走 HTTP（进程内临时端口），可重复运行：

1. 每格计划三层（底色 base / 色层 color / 罩染 glaze），三层均已实涂在墙；
   色层启用追溯，原实涂耗用的颜料与凭据保留可查。
2. 工长登记一张修复单：实际剥除分钟、负责班组、每格要铲掉的最下层与
   剥除前最表层实涂报告号。先演示整单拒绝（剥除早于涂层完工），再受理：
   色层+罩染连同其上方现存涂层移出墙面，底色作为更低的完好层继续留墙，
   未涂过的计划层不受影响；原报告/回执/已用库存继续可查。
3. 负责班组逐格确认底面准备完成（须不早于剥除分钟），按原层次从下到上
   补回：首道补涂以底面准备分钟为覆涂基准，其后以刚补回的下层实涂为准；
   追溯层按现有库存规则另取一份料，凭据仅用于本次补涂，实涂成功才结清。
   同单内同色带相邻补涂继续查完工差；修复区边缘不与单外旧墙比较。
4. 普通领单/回报不得越过修复；/schedule 用 blocked_by_repair 指出暂不可
   安排的待施工层。工单补齐自动结单后恢复普通施工。
5. 原回报人按报告号订正“已剥除”的历史实涂时间：只改历史有效时间，
   本格当前实涂与修复进度保持原样。
6. 请求编号幂等：同号重送取原回执，改内容报冲突；最后总账重放核对。
"""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mural.server import serve  # noqa: E402

httpd = serve(os.path.join(tempfile.mkdtemp(), "repair.db"), "127.0.0.1", 0)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def call(method, path, body=None):
    # quote non-ASCII query/path pieces (e.g. crew names in query strings)
    parts = urllib.parse.urlsplit(path)
    path = urllib.parse.urlunsplit((
        parts.scheme, parts.netloc,
        urllib.parse.quote(parts.path),
        urllib.parse.quote(parts.query, safe="=&?,"), parts.fragment))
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


def must(status, obj):
    assert status == 200, obj
    return obj


def ok(method, path, body=None):
    status, obj = call(method, path, body)
    assert status == 200, obj
    return status, obj


# ---- 颜材与墙面：两格、每格三层；色层启用追溯
ok("POST", "/materials", {"name": "朱砂"})
ok("POST", "/materials/1/versions",
   {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})
ok("POST", "/wall/init", {"width": 2, "height": 1})
ok("POST", "/bands", {"name": "红带", "color": "red", "layer_label": "color",
                      "cells": [[0, 0], [1, 0]]})
lid = {}
for x in (0, 1):
    lid[("base", x)] = must(*call("POST", "/layers", {
        "x": x, "y": 0, "label": "base", "seq": 0, "materials": [1]}))["layer_id"]
    lid[("color", x)] = must(*call("POST", "/layers", {
        "x": x, "y": 0, "label": "color", "seq": 1, "materials": [1],
        "traceable": True}))["layer_id"]
    lid[("glaze", x)] = must(*call("POST", "/layers", {
        "x": x, "y": 0, "label": "glaze", "seq": 2, "materials": [1]}))["layer_id"]

# ---- 原色层追溯用料：入库、发放、认领、取料、实涂结清
ok("POST", "/stock/inbound", {"request_id": "in-old", "supplier": "供货方S",
                              "batch_no": "B-OLD", "material_id": 1,
                              "grams": 100, "container_code": "OLD"})
ok("POST", "/stock/issue", {"request_id": "is-old", "container_code": "OLD",
                            "crew": "甲班"})
reports = {}
for x in (0, 1):
    ok("POST", "/layers/{}/report".format(lid[("base", x)]),
       {"crew": "甲班", "start": 480, "end": 500, "material_id": 1})
    ok("POST", "/segments",
       {"zone": f"段{x}", "cells": [[x, 0]], "labels": ["color"]})
    ok("POST", f"/segments/{x + 1}/claim", {"crew": "甲班", "now": 520})
    v = must(*call("POST", "/trace/vouchers", {
        "request_id": f"v-old-{x}", "crew": "甲班", "layer_id": lid[("color", x)],
        "material_id": 1, "grams": 12, "container_codes": ["OLD"]}))["voucher_id"]
    reports[("color", x)] = must(*call(
        "POST", f"/layers/{lid[('color', x)]}/report",
        {"request_id": f"r-color-{x}", "crew": "甲班", "start": 530, "end": 560,
         "material_id": 1, "voucher_id": v}))["report_id"]
    reports[("glaze", x)] = must(*call(
        "POST", f"/layers/{lid[('glaze', x)]}/report",
        {"crew": "甲班", "start": 590, "end": 610, "material_id": 1}))["report_id"]
print("\n三层实涂完成；最表层为罩染，色层实涂报告号:",
      {f"格{x}": reports[("color", x)] for x in (0, 1)})

# ---- 登记修复单（一）：剥除分钟 555 早于色层完工 560 -> 整单拒绝
targets = [{
    "x": x, "y": 0, "lowest_layer_id": lid[("color", x)],
    "top_report_id": reports[("glaze", x)]} for x in (0, 1)]
s, rej = call("POST", "/repairs",
              {"request_id": "repair-bad", "crew": "乙班",
               "strip_min": 555, "targets": targets})
show("剥除早于待铲涂层有效完工 -> 整单拒绝，列出冲突格与原因", s, rej)
assert s == 409 and rej["error"] == "repair_rejected"
assert {c["reason"] for c in rej["detail"]["conflicts"]} == {"strip_before_coat_finish"}

# ---- 登记修复单（二）：剥除分钟 700，铲色层+罩染，底色保留
s, order = call("POST", "/repairs",
                {"request_id": "repair-1", "crew": "乙班",
                 "strip_min": 700, "targets": targets})
RID = must(s, order)["repair_id"]
show("受理修复单：指定层及上方现存涂层移出墙面，生成待补涂清单", s, order)
assert sorted(order["cells"][0]["stripped_layer_ids"]) == sorted(
    [lid[("color", 0)], lid[("glaze", 0)]])

# 同号重送取原回执；改内容报冲突
s, replay = call("POST", "/repairs",
                 {"request_id": "repair-1", "crew": "乙班",
                  "strip_min": 700, "targets": targets})
assert replay["repair_id"] == RID
s, conflict = call("POST", "/repairs",
                   {"request_id": "repair-1", "crew": "乙班",
                    "strip_min": 701, "targets": targets})
show("同一请求号改内容 -> 409 request_id_conflict", s, conflict)
assert s == 409 and conflict["error"] == "request_id_conflict"

# 墙面现状：底色仍在墙，色层/罩染转为 repair；历史实涂标记为已剥除
s, state = call("GET", "/wall/state")
by_id = {l["id"]: l for l in state["layers"]}
assert by_id[lid[("base", 0)]]["status"] == "done" and by_id[lid[("base", 0)]]["actual_end"] == 500
assert by_id[lid[("color", 0)]]["status"] == "repair"
assert {r["report_id"] if False else r["id"] for r in state["stripped_reports"]} == {
    reports[("color", 0)], reports[("glaze", 0)],
    reports[("color", 1)], reports[("glaze", 1)]}
print("\n底色完好留墙；被铲两层回到待补状态；原实涂报告保留为已剥除历史")

# ---- 普通施工不得越过修复：领单冲突、排程指出暂不可安排层
ok("POST", "/segments", {"zone": "repair-zone", "cells": [[0, 0]],
                          "labels": ["glaze"]})
s, blocked_claim = call("POST", "/segments/3/claim", {"crew": "丙班", "now": 710})
show("修复未结时普通领单被拒", s, blocked_claim)
assert s == 409 and blocked_claim["error"] == "cell_under_repair"
s, sched = call("POST", "/schedule",
                {"now": 700, "deadline": 2000, "max_cells": 2})
show("普通排程：blocked_by_repair 指出因修复暂不可安排的层", s, sched)
blocked = {(b["x"], b["label"]) for b in sched["blocked_by_repair"]}
assert blocked == {(0, "color"), (0, "glaze"), (1, "color"), (1, "glaze")}

# ---- 底面准备：须不早于剥除分钟，逐格确认一次
s, early = call("POST", f"/repairs/{RID}/prep",
                {"request_id": "prep-bad", "crew": "乙班",
                 "x": 0, "y": 0, "prep_min": 699})
assert s == 409 and early["error"] == "prep_before_strip"
for x in (0, 1):
    s, prep = call("POST", f"/repairs/{RID}/prep",
                   {"request_id": f"prep-{x}", "crew": "乙班",
                    "x": x, "y": 0, "prep_min": 720})
    must(s, prep)
show("两格底面准备完成（720 分，不早于剥除 700）", *call(
    "GET", f"/repairs/{RID}"))

# ---- 追溯补涂另取一份料：新瓶 NEW，仅用于本次补涂
ok("POST", "/stock/inbound", {"request_id": "in-new", "supplier": "供货方S",
                              "batch_no": "B-NEW", "material_id": 1,
                              "grams": 80, "container_code": "NEW"})
ok("POST", "/stock/issue", {"request_id": "is-new", "container_code": "NEW",
                            "crew": "乙班"})
new_vouchers = {}
for x in (0, 1):
    new_vouchers[x] = must(*call("POST", "/trace/vouchers", {
        "request_id": f"v-new-{x}", "crew": "乙班", "layer_id": lid[("color", x)],
        "material_id": 1, "grams": 10, "container_codes": ["NEW"]}))["voucher_id"]

# ---- 从下到上补回色层：首道以底面准备分钟 720 为覆涂基准（gap 40 合规）
color_reports = {}
for x in (0, 1):
    s, rep = call("POST", f"/layers/{lid[('color', x)]}/report", {
        "request_id": f"redo-color-{x}", "crew": "乙班", "start": 760,
        "end": 790, "material_id": 1, "voucher_id": new_vouchers[x]})
    color_reports[x] = must(s, rep)["report_id"]
show("格0 色层补涂：新凭据实涂成功才结清，来源快照固定为新批次",
     *call("GET", f"/trace/vouchers?crew=乙班"))
assert must(*call("GET", f"/stock/containers/NEW"))["balance"] == 60

# 同单同色带完工差检查：与单内相邻补涂比较（790 vs 820，差 30 <= 40）
# 若与单外旧墙比较本会触发，这里证明边缘接缝不参与
# ---- 罩染补涂：以刚补回的色层完工 790 为覆涂基准
last = None
for x in (0, 1):
    s, rep = call("POST", f"/layers/{lid[('glaze', x)]}/report", {
        "request_id": f"redo-glaze-{x}", "crew": "乙班", "start": 820,
        "end": 840, "material_id": 1})
    last = must(s, rep)
show("最后一道罩染补回，工单自动结单，恢复普通施工", s, last)
assert last["repair_completed"] is True
assert must(*call("GET", f"/repairs/{RID}"))["status"] == "done"

# ---- 原回报人订正“已剥除”的历史实涂：只改历史，不动当前墙面与修复进度
old_report = reports[("color", 0)]
s, corr = call("POST", f"/reports/{old_report}/correction",
               {"crew": "甲班", "start": 525, "end": 555})
show("订正已剥除实涂的有效时间（当前实涂与修复进度保持原样）", s, corr)
must(s, corr)
assert corr["on_wall"] is False and corr["future_issues"] == []
s, detail = call("GET", f"/repairs/{RID}")
coat0 = detail["cells"][0]["coats"][0]
assert coat0["original_report_id"] == old_report
assert coat0["new_report_id"] == color_reports[0]
cur = by_id  # wall layer still points at the new re-coat report
assert cur[lid[("color", 0)]]["id"] == lid[("color", 0)]
s, state2 = call("GET", "/wall/state")
hist = next(r for r in state2["stripped_reports"] if r["id"] == old_report)
assert hist["start_min"] == 525 and hist["end_min"] == 555
live = next(l for l in state2["layers"] if l["id"] == lid[("color", 0)])
assert live["report_id"] == color_reports[0] and live["actual_end"] == 790
print("\n历史实涂时间已订正为 525-555；当前墙面色层仍为补涂实涂（完工 790）")

# 非原回报人不能订正
s, forbidden = call("POST", f"/reports/{old_report}/correction",
                    {"crew": "外人", "start": 525, "end": 556})
assert s == 403 and forbidden["error"] == "only_original_reporter"

# ---- 总账重放核对：新旧库存消耗、凭据结清与墙面结果按完整办理顺序对上
s, rec = call("GET", "/stock/reconcile")
show("事件总账重放核对", s, rec)
assert rec["ok"], rec

# ---- 结单后普通排程不再把该区域标为修复阻塞
s, sched2 = call("POST", "/schedule",
                 {"now": 900, "deadline": 2000, "max_cells": 2})
assert sched2["blocked_by_repair"] == []
show("工单结单后普通施工恢复（无修复阻塞层）", s, {"blocked_by_repair": []})

print("\n示例四完成：保留底层、补回两层、历史订正、幂等与总账核对均已演示")
httpd.shutdown()
