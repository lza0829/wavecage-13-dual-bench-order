# 弦笼 13-dual-bench-order 修复验收报告

生成时刻：2026-12-11 15:01:09.069
绿态样本：`evidence/green/GREEN-20261211-150109.json`
红态样本：`evidence/red/red-sample-latest.json`（修复前基线现场）

## 一、缺陷与修复

原系统只有全局 `_last_solve/_last_asan` 两个槽位，演练内部异工况求解会覆写全局态，
门闩还会跨轮/跨工况回退拼接；前端五处展示没有共同轮次凭据。倒序（先读摘要/先跑演练，
再衔接推进求解）后，闸列灯态与摘要滞留或错配旧值，班次却上涨，演练条与摘要互不认账。

修复（后端 `app/ledger.py` + `app/main.py` + `app/workspace.py`，前端 `src/App.jsx`）：

1. 引入单调**轮次台账**：每次求解/安检/演练生成 `R####` 轮次束，五处展示绑定同一轮；
2. 门闩只由**本轮同工况** solve+asan 计算，删除跨槽位回退；本轮未安检如实显示“未跑”；
3. 按工况保留最新轮次与完整轮次日志，切换邻近工况显示该工况自己的数据；
4. 演练记录持久化 `data-run/ledger/drill-records.jsonl`，带 `甲/乙/旁侧` 路径标记；
5. 前端改为轮次束单一数据源，新增轮次徽标、五处对齐与四闸齐标识、演练台账；
6. 构建增加编译器/源码指纹标记，避免跨工具链误用旧二进制。

## 二、验收矩阵（脚本 `scripts/evidence/run_green.py` 实测）

- 路径甲：推进求解 → 弦床轮廓 → 闸列 → 弦况摘要 → 四项演练。三类工况各一轮含同轮净化安检并留档案：
  正弦安全弦 `sine_safe`、轻拨安全弦 `pluck_safe`、细网格弦 `fine_mesh`。
- 路径乙：摘要只读切入 + 演练切入 → 推进求解 → 净化安检 → 弦床/闸列/摘要复查；
  同样覆盖 sine_safe / pluck_safe / fine_mesh 三类档案；细网格轮中插入旁侧「安检净跑」
  「烫手稳定比」污染探针后再安检收口。
- 四项演练「对照合取 / 稳定比收口 / 能量漂移门 / 安检净跑」在甲乙两路径各有可查验记录（`evidence/drill-records/`）。
- 工况实测档案：`evidence/archives/path{A,B}-{safe,pluck,fine}-*.json`；路径摘要：`evidence/summaries/`。
- 负例控制：只读旧摘要不产生新轮/不计班次；旁侧安检净跑不能刷亮未安检的 fine 摘要；
  旁侧烫手稳定比不覆写 fine 轮、不混入乙路径口径；全过程三类班次单调递升。
- 浏览器真实页面一致性取证（DOM 五面 ↔ /api/rounds 同轮）：`evidence/browser/browser-consistency-latest.md`。
- 20261211-121804 首次绿跑曾因冷构建无并行上限 + DrvFs 扫描抖动触发瞬时 ENOMEM 而中止，
  现场留存于 `evidence/partial-run-20261211-1218-crash/`；其后构建并行度封顶为 2、
  指纹扫描重试降级、GET 客户端重试，本报告对应为修复后完整重跑结果。

## 三、核对结果

127/131 项核对通过；全部通过 = False。

未完全通过，见核对账本失败项。

完整逐项详情见绿态样本 `核对账本` 与 `evidence/green/http-exchanges-20261211-150109.json`。
