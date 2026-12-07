# 民间壁画接力罩染后端

Python(仅标准库)+ SQLite 的 HTTP 后端：长墙整数格、有标签的计划涂层、
版本化颜材/班次规则、同色带完工窗、转角替代衔接、作业段领单、据实存档、
补报修正、持久回执与接力排程。

## 运行

```bash
python3 run_server.py mural.db 8080     # 启动 HTTP 服务
python3 -m unittest discover -s tests   # 测试
python3 examples/relay_demo.py          # 示例一：本地多色带接力
python3 examples/late_reschedule_demo.py# 示例二：迟到重排/修正/冲突
python3 examples/recall_trace_demo.py   # 示例三：混料部分召回/退料/已用补报
python3 examples/repair_demo.py         # 示例四：修复工单(保留底层/补回两层/订正旧报告)
```

## 规则要点

- 所有时间为整数分钟。颜材版本 `(min_recoat, max_recoat, band_window)` 与
  班次版本 `(start_min, end_min)` 按 `valid_from <= 作业实际开始分钟` 取最新。
- 单格覆涂：新层实际开始距该格上一次实际完工须在 `[min_recoat, max_recoat]`
  内，版本取**新层开工时**。
- 同色带：带内相邻格同一层实际完工差 ≤ 颜材窗，版本取**两个作业开始较晚者**
  （同分钟即同一时刻版本）；转角对可用 `band_links.window_override` 替代衔接。
- 已实涂层只增不改地据实存档；新上报的干燥条件（新版本行）只影响未刷层与
  仍可衔接位置，已做墙面绝不当成未做。
- 补报修正仅原回报主体可提交（否则 403），修正后按订正实际时间重新核对
  所有未刷层并返回 `future_issues`。
- 并发领单/刷同一格/接续过期：SQLite `BEGIN IMMEDIATE` + 状态条件更新，
  只有一方得到实际认领，其余得到 409 或 `segment_stale`(待处置)回执。
- 领单、回报、修正均写入 `receipts` 表（含 sha256），可凭 id 查询。

## API 摘要

| 方法/路径 | 说明 |
|---|---|
| POST `/materials`, `/materials/{id}/versions` | 颜材及版本化规则 |
| POST `/shifts`, `/shifts/{id}/versions` | 班次及版本化工时窗 |
| POST `/wall/init`, `/layers` | 墙面格、计划涂层(标签/可用颜材/工时) |
| POST `/bands`, `/band-links` | 同色带、转角替代衔接带 |
| POST `/segments` | 工长按区发作业段（回执） |
| POST `/segments/{id}/claim` | 班组领单（唯一认领/过期待处置，回执） |
| POST `/layers/{id}/report` | 实际回报（校验覆涂窗与色带窗，回执） |
| POST `/reports/{id}/correction` | 局部耗时修正（仅原回报人，回执+重核） |
| POST `/repairs` | 修复工单：登记实际剥除分钟/负责班组/逐格最下层与最表层报告号（回执） |
| POST `/repairs/{id}/prep` | 负责班组逐格确认底面准备完成分钟（回执） |
| GET `/repairs`, `/repairs/{id}` | 修复单清单、修复单进度（逐格剥除/补回/凭据状态） |
| POST `/schedule` | 入参 `now/deadline/shift_ids/max_cells/layer_minutes`；<br>返回可完整执行的作业段序列（即迟延后的可行续接），<br>不可完整排时 `ok:false` 并列出 `conflicts` 与 `missing_layer_ids`；<br>`blocked_by_repair` 列出因未完修复单暂不可安排的层 |
| GET `/wall/state`, `/receipts/{id}` | 墙面状态、回执查询 |

## 起皮修复工单

- 工长一次登记实际剥除分钟、负责班组，以及每个目标格要铲掉的**最下层**
  （`lowest_layer_id` 或 `lowest_layer_label`）和剥除前**最表层实涂报告号**
  `top_report_id`。两份报告都必须是本格仍在墙上的实涂，最表层报告须与当时
  墙面一致，剥除分钟不得早于任一待铲涂层的有效完工时间。
- 任一格条件不符（无此格/最下层不在墙/报告不在墙或非本格/最表层与现状不符/
  剥除早于完工/有未结普通认领/有未结取料凭据/另有未完修复单）即**整单拒绝**，
  返回 `409 repair_rejected` 与每个冲突格的 `reason`，不落任何状态。
- 受理后指定层及其上方现存涂层一同移出墙面（计划层回到 `repair` 待补状态），
  更低的完好层继续留墙，未涂过的计划层保持 `planned`。原实涂报告、回执与已用
  材料继续可查（`reports.on_wall=0`、`/wall/state` 的 `stripped_reports`），
  已用库存仍记消耗。
- 负责班组逐格确认底面准备完成分钟（须 ≥ 剥除分钟，只能确认一次）。补回按原
  层次从下到上：首道补涂以**本格底面准备完成分钟**为覆涂时间基准，其后以刚补回
  的下层实涂结束分钟为准（仍走 `/layers/{id}/report`）。同单内同色带/转角相邻
  补涂继续查完工差；修复区边缘与单外旧墙的接缝单独处理，不与单外实涂比较。
- 补涂继承计划层的许可颜材与追溯要求：追溯层在底面准备后由负责班组按现有库存
  规则**另取一份料**，凭据只用于本次补涂，实涂成功才结清；失败仍待结。
- 工单未结时普通领单（`cell_under_repair`）与普通回报（`not_repair_crew`）不得
  越过修复；`/schedule` 以 `blocked_by_repair` 列出因修复暂不可安排的待施工层。
  全部涂层补回后工单自动结单，该区恢复普通施工。
- 原回报人仍可按报告号订正**已剥除**实涂的时间：只改这份历史实涂的有效时间，
  本格当前实涂与修复进度保持原样（返回 `on_wall:false`）；仍在墙上的实涂订正
  照常重核后续施工（`on_wall:true`）。
- 召回明细同时标注仍在墙与已剥除的实涂（`on_wall`/`stripped_by_repair_id`）；
  复检名单只含仍在墙且命中生效召回的实涂。修复办理均带 `request_id` 幂等，
  并在同一 `BEGIN IMMEDIATE` 事务内追加 `stock_events`（repair_create/
  repair_prep/repair_complete），总账重放与并发/重启结果一致。

## 颜材库存、用料追溯与召回

- 入库登记供货方、批号、颜材编号、容器编号与整克重量；所有克数为正整数。
  `(供货方, 批号)` 固定对应一种颜材，可分多瓶收料；容器编号全局唯一、不复用，
  余额由 `CHECK(balance>=0)` 与办理逻辑共同保证永不为负。
- 分装/混合：从同一持有方的一个或多个同款容器各取指定克数，生成新容器；
  输入瓶按取用量扣减，剩余部分保留原来源。来源按最大余数法做整数分摊，
  取整为 0 的批次仍保留在来源中——新容器的任意用量都涉及全部参与批次
  （支持多级混合，来源克数之和恒等于容器余额）。
- 库房按整瓶发给班组（`/stock/issue`），班组整瓶退库（`/stock/return`）。
- 工长建层时可 `traceable:true` 启用追溯。班组只能对**本班组已认领**的追溯层、
  用自己持有的匹配颜材容器取料，立即扣克并取得绑定班组/墙层/用料来源的凭据；
  同一未涂层同时只有一张待结凭据（部分唯一索引）。
- 实涂仍走 `/layers/{id}/report`：追溯层须带匹配的待结 `voucher_id`，
  成功即结清凭据并把来源快照固定到该实涂报告；回报失败凭据仍待结、可继续办理。
  未用凭据可由取料班组整笔退回，另立容器并保留原来源；已涂与退料互斥。
  未启用追溯的墙层照常回报，返回 `source_status:"untraced"`。
- 具名召回（`/recalls`、`/recalls/{id}/lift`）按供货批次命中：有余量且来源命中的
  容器立即隔离，不能分装/混合/发放/取料，但可退库并继续隔离；命中召回的待结凭据
  列为现场待停用。召回生效后确已用掉的颜料仍可据实补报，墙层随后进入复检名单
  （`/reinspection`）；退料新容器按当前召回判定。解除一项召回后，仍命中其他生效
  召回的对象照常隔离。实涂时间订正走原接口，已确认的用料来源保留。
- 新办理与追溯实涂均需 `request_id`：成功后同号原样重送返回原结果，改内容返回
  409 `request_id_conflict`；失败请求不存档、可重试。
- 每次办理在同一 `BEGIN IMMEDIATE` 事务内追加 `stock_events` 总账行，
  `/stock/reconcile` 可重放总账核对余额、持有方、隔离与凭据结果（重启/并发后一致）。

| 方法/路径 | 说明 |
|---|---|
| POST `/stock/inbound` | 入库（供货方/批号/颜材/容器编号/整克数） |
| POST `/stock/mix` | 同持有方同款容器分装/混合，生成新容器并保留来源 |
| POST `/stock/issue`, `/stock/return` | 整瓶发放给班组、班组整瓶退库 |
| POST `/trace/vouchers`, `/trace/vouchers/{id}/return` | 追溯取料凭据、未用凭据整笔退料 |
| POST `/recalls`, `/recalls/{id}/lift` | 发起/解除具名召回（按供货批次） |
| GET `/stock/containers[?holder=&quarantined=]`, `/stock/containers/{code}` | 现存容器、持有方、来源、隔离状态 |
| GET `/trace/vouchers[?status=&crew=]` | 凭据（待结命中召回者标 `on_site_blocked`） |
| GET `/recalls[?active=]`, `/recalls/{id}`, `/reinspection` | 召回、召回核对视图、复检名单 |
| GET `/stock/ledger`, `/stock/reconcile` | 办理事件总账、重放核对 |
