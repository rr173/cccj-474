"""示例三：混料余料的部分召回 + 召回后同班组的未用退料/已用补报。

全程走 HTTP（进程内临时端口），可重复运行：

1. 两个供货批次 B1/B2 入库；混料瓶 M 含 B1 40g + B2 60g，整瓶发给甲班；
   甲班的两瓶原批次余料 A(B1 剩 60g)、B(B2 剩 40g) 留在库房。
2. 质检员对 B1 发起具名召回：含 B1 余料的 A、M 隔离，纯 B2 的 B 照常可用
   —— 演示“混合后只有部分余料受影响”。
3. 召回前甲班已就两个追溯层各取一张待结凭据；召回生效后：
   - 层 L1 的颜料未用 -> 整笔退回，另立容器 R（按当前召回判定为隔离）；
   - 层 L2 的颜料确已用掉 -> 据实补报实涂，凭据结清，墙层进入复检名单
     （实涂和退料互斥，同一张凭据不可能两头都办）。
4. 请求编号幂等：同号原样重送返回原结果，改内容冲突。
5. 解除 B1 召回后重新隔离判定；最后用 /stock/reconcile 按事件总账核对。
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

httpd = serve(os.path.join(tempfile.mkdtemp(), "recall.db"), "127.0.0.1", 0)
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


def must(status, obj):
    assert status == 200, obj
    return obj


def ok(method, path, body=None):
    status, obj = call(method, path, body)
    assert status == 200, obj
    return status, obj


s, mat = ok("POST", "/materials", {"name": "朱砂"})
MID = mat["material_id"]
ok("POST", f"/materials/{MID}/versions",
   {"valid_from": 0, "min_recoat": 30, "max_recoat": 240, "band_window": 40})

# ---- 入库：B1 两瓶、B2 两瓶（同批号可分多瓶）
for code, batch, grams in (("A", "B1", 100), ("A2", "B1", 100),
                           ("B", "B2", 100), ("B2b", "B2", 100)):
    ok("POST", "/stock/inbound",
               {"request_id": f"in-{code}", "supplier": "供货方S", "batch_no": batch,
                "material_id": MID, "grams": grams, "container_code": code})

# ---- 混料：从 A 取 40g、B 取 60g 生成新瓶 M；余料沿用原来源
s, mix = call("POST", "/stock/mix",
              {"request_id": "mix-M", "new_container_code": "M",
               "inputs": [{"container_code": "A", "grams": 40},
                          {"container_code": "B", "grams": 60}]})
must(s, mix)
show("混料 M 生成（B1 40g + B2 60g；A 余 60g 仍为 B1，B 余 40g 仍为 B2）", s, mix)
assert {x["batch_no"]: x["grams"] for x in mix["sources"]} == {"B1": 40, "B2": 60}
assert ok("GET", "/stock/containers/A")[1]["balance"] == 60

# ---- 库房整瓶发 M 给甲班
ok("POST", "/stock/issue",
   {"request_id": "issue-M", "container_code": "M", "crew": "甲班"})

# ---- 工长建两个启用追溯的墙层，并由甲班认领
ok("POST", "/wall/init", {"width": 2, "height": 1})
layers = {}
for x in (0, 1):
    s, r = call("POST", "/layers",
                {"x": x, "y": 0, "label": "trace-coat", "seq": 0,
                 "materials": [MID], "est_minutes": 30, "traceable": True})
    layers[x] = must(s, r)["layer_id"]
    ok("POST", "/segments",
       {"zone": f"段{x}", "cells": [[x, 0]], "labels": ["trace-coat"]})
    s, claim = call("POST", f"/segments/{x + 1}/claim", {"crew": "甲班", "now": 480})
    must(s, claim)

# ---- 召回前取两张待结凭据（每层一张），各 25g
vouchers = {}
for x in (0, 1):
    s, r = call("POST", "/trace/vouchers",
                {"request_id": f"draw-L{x}", "crew": "甲班", "layer_id": layers[x],
                 "material_id": MID, "grams": 25, "container_codes": ["M"]})
    vouchers[x] = must(s, r)["voucher_id"]
show("待结凭据两张（同号重送返回原结果）", *call(
    "POST", "/trace/vouchers",
    {"request_id": "draw-L0", "crew": "甲班", "layer_id": layers[0],
     "material_id": MID, "grams": 25, "container_codes": ["M"]}))

# ---- 质检员对 B1 发起具名召回
s, recall = call("POST", "/recalls",
                 {"request_id": "recall-B1", "name": "B1召回令",
                  "supplier": "供货方S", "batch_no": "B1", "inspector": "质检丁"})
RID = must(s, recall)["recall_id"]
show("发起 B1 召回：A/A2/M 隔离，纯 B2 的 B、B2b 不受影响", s, recall)
assert ok("GET", "/stock/containers/A")[1]["quarantined"] is True
assert ok("GET", "/stock/containers/M")[1]["quarantined"] is True
assert ok("GET", "/stock/containers/B")[1]["quarantined"] is False

# 隔离瓶不能再分装/混合/发放/取料
s, blocked = call("POST", "/stock/mix",
                  {"request_id": "bad-mix", "new_container_code": "X",
                   "inputs": [{"container_code": "M", "grams": 5}]})
show("对隔离瓶 M 再混合被拒", s, blocked)
assert s == 409 and blocked["error"] == "container_quarantined"

# 待结凭据列为现场待停用
s, open_list = call("GET", "/trace/vouchers?status=open")
assert all(v["on_site_blocked"] for v in open_list["vouchers"])
show("命中召回的待结凭据（现场待停用）", s, open_list)

# ---- 场景一：L1 未用 -> 整笔退回库房，另立容器 R 并保留原用料来源
s, ret = call("POST", f"/trace/vouchers/{vouchers[0]}/return",
              {"request_id": "return-L1", "crew": "甲班", "new_container_code": "R"})
must(s, ret)
show("未用凭据整笔退料：新瓶 R 含 B1+B2 来源，按当前召回隔离", s, ret)
assert ret["quarantined"] is True
assert {x["batch_no"] for x in ret["sources"]} == {"B1", "B2"}
# 互斥：已退凭据不能再结报
s, dup = call("POST", f"/layers/{layers[0]}/report",
              {"request_id": "late-L1", "crew": "甲班", "start": 500, "end": 530,
               "material_id": MID, "voucher_id": vouchers[0]})
show("退料后再凭同一凭据报实涂被拒（互斥）", s, dup)
assert s == 409 and dup["error"] == "voucher_not_open"

# ---- 场景二：L2 确已用掉 -> 召回生效仍可据实补报，随后进入复检名单
s, rep = call("POST", f"/layers/{layers[1]}/report",
              {"request_id": "report-L2", "crew": "甲班", "start": 500, "end": 530,
               "material_id": MID, "voucher_id": vouchers[1]})
must(s, rep)
show("已用颜料据实补报：凭据结清，来源固定为 B1+B2，进入复检", s, rep)
assert rep["reinspect"] is True and rep["source_status"] == "traced"
# 同号原样重送 -> 原结果；改内容 -> 冲突
s, replay = call("POST", f"/layers/{layers[1]}/report",
                 {"request_id": "report-L2", "crew": "甲班", "start": 500, "end": 530,
                  "material_id": MID, "voucher_id": vouchers[1]})
assert replay["report_id"] == rep["report_id"]
s, conflict = call("POST", f"/layers/{layers[1]}/report",
                   {"request_id": "report-L2", "crew": "甲班", "start": 501, "end": 531,
                    "material_id": MID, "voucher_id": vouchers[1]})
show("同一请求编号改内容 -> 409 冲突", s, conflict)
assert s == 409 and conflict["error"] == "request_id_conflict"

s, reins = call("GET", "/reinspection")
show("复检名单（已实涂且命中生效召回的墙层与原报告）", s, reins)
assert [l["layer_id"] for l in reins["layers"]] == [layers[1]]
assert reins["layers"][0]["report"]["start_min"] == 500

# ---- 按生效召回核对：现存容器/持有方、待结凭据、已实涂墙层和原报告
s, detail = call("GET", f"/recalls/{RID}")
show("召回核对视图", s, detail)
codes = {c["code"]: c["holder"] for c in detail["containers"]}
assert codes["A"] == "WAREHOUSE" and codes["R"] == "WAREHOUSE"
assert all(l["reinspect"] for l in detail["coated_layers"])

# ---- 解除召回：命中其他生效召回的对象仍隔离（此处无其他召回 -> 全部解除）
s, lift = call("POST", f"/recalls/{RID}/lift",
               {"request_id": "lift-B1", "inspector": "质检丁"})
must(s, lift)
assert ok("GET", "/stock/containers/M")[1]["quarantined"] is False
assert ok("GET", "/stock/containers/R")[1]["quarantined"] is False
show("解除 B1 召回后 M、R 解除隔离", s, lift)

# ---- 事件总账重放核对：余额、持有方、隔离状态与凭据结果一致
s, rec = call("GET", "/stock/reconcile")
show("按完整办理顺序重放核对", s, rec)
assert rec["ok"], rec

# ---- 未启用追溯的墙层照常回报，来源列为未追溯
s, plain = call("POST", "/layers",
                {"x": 0, "y": 1, "label": "plain", "seq": 0, "materials": [MID]})
pid = must(s, plain)["layer_id"]
s, pr = call("POST", f"/layers/{pid}/report",
             {"crew": "乙班", "start": 600, "end": 630, "material_id": MID})
assert pr["source_status"] == "untraced" and pr["voucher_id"] is None
show("未追溯墙层照常回报", s, pr)

print("\n示例三完成：部分余料隔离、未用退料与已用补报分流、复检名单与幂等均已演示")
httpd.shutdown()
