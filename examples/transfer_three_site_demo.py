"""示例五：跨库整瓶颜料调拨（三站、纯文件交接、可重复运行）。

三个站点各自运行独立的 Python + SQLite HTTP 服务（进程内临时端口），
彼此不共享存储、也不做在线协调；交接只通过随实物拷贝的 JSON 文件完成，
本示例用内存中的 `handover` 目录模拟 U 盘/随货文件的“拷贝”动作。

覆盖场景：
  0. 三个站点配置稳定且互不相同的站点编号；旧容器在配置时回填实物身份。
  1. S1 -> S2 调拨两瓶（A 含两个供货批次，B 含另一批次），导出交接清单，
     演示部分到货：先只签收 A，B 尚未到货不能登记；再到货并拒收 B。
  2. 拒收返库：S2 导出结果文件，S1 吸收后 B 仍锁定，据实登记运回后 B 重新
     可用；A 已归 S2，S1 不能再发。
  3. 已到货的瓶继续转库：S2 把 A 转发给第三站 S3（实物身份跨站不变），
     之后把旧的 S1->S2 清单重新交给 S2 —— 只返回已办理结果，已转走的
     库存不会重新出现。
  4. 停止一站服务再恢复交接：关掉 S2 的 HTTP 服务，期间无法办理；重新拉起
     后凭持久化的文件与状态继续完成剩余交接。
  全程穿插重复拷贝、乱序结果、篡改文件与请求号幂等，最后三站总账核对。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mural.server import serve  # noqa: E402

# --------------------------------------------------------------------- sites
TMP = tempfile.mkdtemp(prefix="mural-transfer-")
HANDOVER = os.path.join(TMP, "handover")          # 模拟随货文件的拷贝目录
os.makedirs(HANDOVER, exist_ok=True)
DBDIR = os.path.join(TMP, "db")
os.makedirs(DBDIR, exist_ok=True)


class Site:
    """One independently run warehouse service, started/stopped on demand."""

    def __init__(self, site_id, name):
        self.site_id = site_id
        self.name = name
        self.db_path = os.path.join(DBDIR, f"{site_id}.db")
        self.httpd = None
        self.port = None
        self._thread = None

    def start(self):
        # a brand-new ThreadingHTTPServer over the SAME database file models a
        # service restart: all state is persisted in SQLite and comes back
        self.httpd = serve(self.db_path, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        print(f"  [{self.name}] service up on 127.0.0.1:{self.port}"
              f" (db={self.db_path})")

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
            print(f"  [{self.name}] service stopped")

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


S1, S2, S3 = Site("S1", "长安总库"), Site("S2", "敦煌分库"), Site("S3", "凉州分库")
_req_seq = 0


def rid(tag):
    global _req_seq
    _req_seq += 1
    return f"{tag}-{_req_seq}"


def must(site, method, path, body=None, label=""):
    status, obj = site.call(method, path, body)
    assert status == 200, f"{site.name} {label} -> {status} {obj}"
    return obj


def expect_error(site, method, path, body, code, label=""):
    status, obj = site.call(method, path, body)
    assert status == 409 and obj["error"] == code, \
        f"{site.name} {label} -> expected {code}, got {status} {obj}"
    print(f"  [{site.name}] {label}: 按预期拒绝 ({code})")
    return obj


def title(t):
    print("\n" + "=" * 72 + f"\n{t}\n" + "=" * 72)


def copy_file(payload, filename):
    """Persist a handover file to the shared 'USB stick' directory."""
    path = os.path.join(HANDOVER, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"  -> 交接文件已拷贝: {os.path.relpath(path, TMP)}")
    return path


def load_file(filename):
    with open(os.path.join(HANDOVER, filename), encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------- 0. boot + config
title("场景 0：三个站点独立启动，配置稳定且不同的站点编号")
for s in (S1, S2, S3):
    s.start()

for s in (S1, S2, S3):
    must(s, "POST", "/site/config",
         {"request_id": rid("cfg"), "site_id": s.site_id, "site_name": s.name},
         "configure site")
# re-configuring with a different id is refused; the same id is a replay
expect_error(S1, "POST", "/site/config",
             {"request_id": rid("cfg-bad"), "site_id": "S9"}, "site_id_conflict",
             "改写站点编号")
replay = must(S1, "POST", "/site/config",
              {"request_id": rid("cfg-ok"), "site_id": "S1", "site_name": S1.name})
assert replay["replayed"] is True

# ------------------------------------------------------------- seed stock at S1
title("场景 0 续：S1 入库并混出两瓶，登记跨站实物身份")
mat = must(S1, "POST", "/materials", {"name": "朱砂"})["material_id"]
for batch, grams in (("B1", 60), ("B2", 40), ("B3", 80)):
    must(S1, "POST", "/stock/inbound", {
        "request_id": rid("in"), "supplier": "矿料行", "batch_no": batch,
        "material_id": mat, "grams": grams, "container_code": f"raw-{batch}"})
# bottle A = B1 60g + B2 40g ; bottle B = B3 80g
must(S1, "POST", "/stock/mix", {
    "request_id": rid("mix"), "new_container_code": "A",
    "inputs": [{"container_code": "raw-B1", "grams": 60},
               {"container_code": "raw-B2", "grams": 40}]})
must(S1, "POST", "/stock/mix", {
    "request_id": rid("mix"), "new_container_code": "B",
    "inputs": [{"container_code": "raw-B3", "grams": 80}]})
for code in ("A", "B"):
    info = must(S1, "GET", f"/stock/containers/{code}")
    print(f"  [S1] 瓶 {code}: 实物身份 {info['bottle_guid']},"
          f" 余额 {info['balance']}g, 来源 {[s['batch_no'] for s in info['sources']]}")

# ------------------------------------------------------------- 1. create dispatch
title("场景 1：S1 向 S2 调拨 A、B 两瓶并导出交接清单")
must(S1, "POST", "/transfers", {
    "request_id": rid("ship"), "transfer_no": "TR-001",
    "dest_site": "S2", "container_codes": ["A", "B"]})
manifest = must(S1, "GET", "/transfers/TR-001/manifest")
copy_file(manifest, "TR-001-manifest.json")
assert "material_id" not in json.dumps(manifest), "清单不得携带本地自增 id"
print("  清单只含业务身份（颜材名/供货方/批号）与实物身份 bottle_guid")

# shipped bottles are locked at the sender
expect_error(S1, "POST", "/stock/issue",
             {"request_id": rid("iss"), "container_code": "A", "crew": "甲班"},
             "container_in_transfer", "发放已发出的 A")
expect_error(S1, "POST", "/stock/mix",
             {"request_id": rid("m"), "new_container_code": "X",
              "inputs": [{"container_code": "A", "grams": 5}]},
             "container_in_transfer", "分装已发出的 A")
# sender cannot unilaterally cancel by reusing the number with other content
expect_error(S1, "POST", "/transfers",
             {"request_id": rid("ship2"), "transfer_no": "TR-001",
              "dest_site": "S2", "container_codes": ["A"]},
             "transfer_content_conflict", "单方改动已发出的调拨单")

# ------------------------------------------------------------- 2. partial arrival
title("场景 2：部分到货——S2 先只收到 A 并签收，B 未到货不能登记")
m_file = load_file("TR-001-manifest.json")
# wrong destination refuses the file
expect_error(S3, "POST", "/transfers/intake",
             {"request_id": rid("in"), "file": m_file}, "wrong_destination",
             "目的站不符的清单")
# tampered file fails the integrity hash before any business read
tampered = json.loads(json.dumps(m_file))
tampered["bottles"][0]["grams"] += 1
expect_error(S2, "POST", "/transfers/intake",
             {"request_id": rid("in"), "file": tampered},
             "transfer_file_hash_mismatch", "被篡改的清单")

r = must(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": m_file,
    "arrivals": [{"bottle_guid": "S1:A", "grams": 100}]})
print(f"  [S2] 受理后仍欠缺到货: {r['awaiting_arrival_guids']}")
expect_error(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": m_file,
    "decisions": [{"bottle_guid": "S1:B", "action": "accepted",
                   "local_container_code": "Bx"}]},
    "bottle_not_arrived", "签收未到货的 B")
# A arrives and is accepted whole under S2's own local code
r = must(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": m_file,
    "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                   "local_container_code": "DH-A"}]})
dec = [d for d in r["decisions"] if d.get("local_container_code") == "DH-A"][0]
print(f"  [S2] A 已整瓶签收为本地瓶号 DH-A（隔离={dec['quarantined']}）")
# the received bottle flows through the ORIGINAL stock entry and recall rules
got = must(S2, "GET", "/stock/containers/DH-A")
assert got["holder"] == "WAREHOUSE" and got["balance"] == 100
assert got["bottle_guid"] == "S1:A"
print(f"  [S2] 通过原库存入口查到 DH-A，来源批次 {[s['batch_no'] for s in got['sources']]}")

# ------------------------------------------------------------- 3. reject B
title("场景 3：B 到货但被拒收；拒收瓶不进入 S2 可用库存")
r = must(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": m_file,
    "arrivals": [{"bottle_guid": "S1:B", "grams": 80}],
    "decisions": [{"bottle_guid": "S1:B", "action": "rejected",
                   "reason": "瓶身渗漏，外包装破损"}]})
assert r["status"] == "closed"
status, _ = S2.call("GET", "/stock/containers/DH-B")
assert status == 404, "拒收瓶不得在收货库产生容器"
print("  [S2] B 已拒收且无本地容器，交接单关闭；实物仍在返还途中")

# receiver exports the result file; a repeated export is byte-identical
result = must(S2, "GET", "/transfer-inbox/TR-001/result")
copy_file(result, "TR-001-result-r1.json")
result_again = must(S2, "GET", "/transfer-inbox/TR-001/result")
assert result_again["content_hash"] == result["content_hash"]

# ------------------------------------------------------------- 4. result -> S1
title("场景 4：S1 吸收交接结果；拒收瓶返库后才重新可用")
res_file = load_file("TR-001-result-r1.json")
back = must(S1, "POST", "/transfers/import-result",
            {"request_id": rid("res"), "file": res_file})
print("  [S1] 各瓶状态:",
      {b["bottle_guid"]: b["status"] for b in back["bottles"]})
# re-sending the same result file is a pure replay (even after B returns later)
again = must(S1, "POST", "/transfers/import-result",
             {"request_id": rid("res"), "file": res_file})
assert all(a["replayed"] for a in again["applied"])
print("  [S1] 结果文件重复拷贝：全部按已办理结果返回，无重复动作")

# A is gone from S1's dominion; B stays locked until physically returned
expect_error(S1, "POST", "/stock/issue",
             {"request_id": rid("i"), "container_code": "A", "crew": "乙班"},
             "container_in_transfer", "再次发出已归 S2 的 A")
expect_error(S1, "POST", "/transfers/returns",
             {"request_id": rid("rt"), "transfer_no": "TR-001",
              "bottle_guids": ["S1:A"]},
             "return_without_rejection", "把已签收的 A 当拒收退回")
# B cannot be re-stocked without the truthful return registration
expect_error(S1, "POST", "/stock/issue",
             {"request_id": rid("i"), "container_code": "B", "crew": "乙班"},
             "container_in_transfer", "拒收未运回就发放 B")
must(S1, "POST", "/transfers/returns", {
    "request_id": rid("rt"), "transfer_no": "TR-001",
    "bottle_guids": ["S1:B"]})
issued = must(S1, "POST", "/stock/issue", {
    "request_id": rid("i"), "container_code": "B", "crew": "乙班"})
print(f"  [S1] B 据实登记运回后重新入库，可发放给 {issued['holder']}")
must(S1, "POST", "/stock/return",
     {"request_id": rid("i"), "container_code": "B", "crew": "乙班"})

# ------------------------------------------------------------- 5. hop to S3
title("场景 5：S2 把已签收的 A 继续调拨给第三站 S3（实物身份不变）")
must(S2, "POST", "/transfers", {
    "request_id": rid("ship"), "transfer_no": "TR-002",
    "dest_site": "S3", "container_codes": ["DH-A"]})
m2 = must(S2, "GET", "/transfers/TR-002/manifest")
assert m2["bottles"][0]["bottle_guid"] == "S1:A", "跨站实物身份必须延续"
copy_file(m2, "TR-002-manifest.json")
must(S3, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": load_file("TR-002-manifest.json"),
    "arrivals": [{"bottle_guid": "S1:A", "grams": 100}],
    "decisions": [{"bottle_guid": "S1:A", "action": "accepted",
                   "local_container_code": "LZ-A"}]})
res2 = must(S3, "GET", "/transfer-inbox/TR-002/result")
must(S2, "POST", "/transfers/import-result",
     {"request_id": rid("res"), "file": res2})
assert must(S2, "GET", "/stock/containers/DH-A")["disposition"] == "transferred"
print("  [S2] A 已转给 S3，本地标记 transferred；S3 以 LZ-A 纳入库存")

# old S1->S2 manifest re-delivered to S2 after the bottle moved on
old = load_file("TR-001-manifest.json")
before = must(S2, "GET", "/stock/containers")
replay2 = must(S2, "POST", "/transfers/intake",
               {"request_id": rid("in"), "file": old})
after = must(S2, "GET", "/stock/containers")
assert replay2["file_replayed"] is True
assert [(c["code"], c["disposition"]) for c in before["containers"]] == \
       [(c["code"], c["disposition"]) for c in after["containers"]]
print("  [S2] 旧清单重送只返回已办理结果，已转走的库存没有重新出现")

# cross-site identity lookup: each site keeps its own alias plus the transfer
# history it participated in; the guid is the same physical bottle everywhere
for s in (S1, S2, S3):
    identity = must(s, "GET", "/bottles/S1:A")
    aliases = [(a["site_id"], a["local_container_code"])
               for a in identity["aliases"]]
    roles = sorted({h["side"] for h in identity["history"]})
    print(f"  [{s.name}] S1:A 本地别名 {aliases}，本站参与角色 {roles}")
    assert identity["first_origin_site"] == "S1"

# ------------------------------------------------------------- 6. stop / restart
title("场景 6：停止 S2 服务再恢复，交接状态从 SQLite 完整恢复")
S2.stop()
try:
    urllib.request.urlopen(f"http://127.0.0.1:{S2.port}/site", timeout=2)
    raised = False
except Exception:
    raised = True
assert raised
print("  S2 停机期间无法办理任何交接（连接被拒）")
S2.start()
# all transfer state survived the restart: TR-001 was received here, TR-002
# was dispatched from here, so they live in the two different ledgers
inbox = must(S2, "GET", "/transfer-inbox")
nos_in = {r["transfer_no"]: r["status"] for r in inbox["receipts"]}
outbox = must(S2, "GET", "/transfers")
nos_out = {t["transfer_no"]: t["status"] for t in outbox["transfers"]}
assert nos_in == {"TR-001": "closed"}, nos_in
assert nos_out == {"TR-002": "closed"}, nos_out
print("  S2 恢复后状态完整: 收货箱", nos_in, "发货箱", nos_out)
# a fresh partial handover proves the workflow continues after restart
must(S1, "POST", "/stock/inbound", {
    "request_id": rid("in"), "supplier": "矿料行", "batch_no": "B9",
    "material_id": mat, "grams": 20, "container_code": "C"})
must(S1, "POST", "/transfers", {
    "request_id": rid("ship"), "transfer_no": "TR-003",
    "dest_site": "S2", "container_codes": ["C"]})
m3 = must(S1, "GET", "/transfers/TR-003/manifest")
copy_file(m3, "TR-003-manifest.json")
r = must(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": load_file("TR-003-manifest.json")})
print("  恢复后新调拨 TR-003 受理，待到货:", r["awaiting_arrival_guids"])
# out-of-order: a decision arriving before the physical bottle is refused
expect_error(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": load_file("TR-003-manifest.json"),
    "decisions": [{"bottle_guid": "S1:C", "action": "accepted",
                   "local_container_code": "DH-C"}]},
    "bottle_not_arrived", "乱序：未到货先签收")
must(S2, "POST", "/transfers/intake", {
    "request_id": rid("in"), "file": load_file("TR-003-manifest.json"),
    "arrivals": [{"bottle_guid": "S1:C", "grams": 20}],
    "decisions": [{"bottle_guid": "S1:C", "action": "accepted",
                   "local_container_code": "DH-C"}]})
res3 = must(S2, "GET", "/transfer-inbox/TR-003/result")
must(S1, "POST", "/transfers/import-result",
     {"request_id": rid("res"), "file": res3})
print("  补齐到货与签收后，TR-003 完成交接")

# ------------------------------------------------------------- 7. reconcile
title("场景 7：三站独立总账重放核对（余额/持有方/隔离/调拨锁定/实物身份）")
for s in (S1, S2, S3):
    rec = must(s, "GET", "/stock/reconcile")
    assert rec["ok"], rec["problems"]
    print(f"  [{s.name}] reconcile ok：容器 {rec['containers']} 个，"
          f"事件 {rec['events']} 条，无问题")

# sender can trace every bottle's final disposition
detail = must(S1, "GET", "/transfers/TR-001")
print("\n  S1 对 TR-001 各瓶的最终追溯:")
for b in detail["bottles"]:
    print(f"    {b['bottle_guid']}: {b['status']}")

for s in (S1, S2, S3):
    s.stop()
shutil.rmtree(TMP, ignore_errors=True)
print("\n全部场景通过，临时数据库与交接文件已清理。")
