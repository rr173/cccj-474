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
| POST `/schedule` | 入参 `now/deadline/shift_ids/max_cells/layer_minutes`；<br>返回可完整执行的作业段序列（即迟延后的可行续接），<br>不可完整排时 `ok:false` 并列出 `conflicts` 与 `missing_layer_ids` |
| GET `/wall/state`, `/receipts/{id}` | 墙面状态、回执查询 |
