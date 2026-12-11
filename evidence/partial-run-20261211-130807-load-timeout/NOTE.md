# 事故留存：20261211-130807 负载挤占导致的 ASan 闸限超时（绿跑第 2 次）

- 留存时刻：2026-12-11 13:34（在第 3 次绿跑 `20261211-133641` 启动前，把当时规范位上的失败现场整体拷贝到本目录冻结）
- 对应后台任务：`b6111bnf3`（命令 `python3 scripts/evidence/run_green.py`，日志副本 `logs/run-green2.log`）
- 运行时间窗：约 13:08:07 – 13:18（样本时间戳 `20261211-130807`；台账末条演练时刻 13:17:50）
- 结果：**108/131 项核对通过，`GREEN_RC=2`**（失败 23 项，逐项见 `ACCEPTANCE-REPORT-FAILED-130807.md` 与 `green/green-sample-20261211-130807.json` 的 `核对账本`）
- 本目录为只读事故现场，不参与最终绿态样本的覆盖；同名规范位产物在后续成功绿跑中由新时间戳文件接替。

## 一、直接现象

同一轮验收里，普通（非 ASan）求解二进制墙钟仅几十到几百毫秒，而净化（ASan）二进制的墙钟被放大到 **36–46 秒**：

| 现场调用 | 记录耗时（墙钟 ms） | 后果 |
| --- | --- | --- |
| 甲·fine_mesh 净化安检（R0003） | 46296 | 超过 30000ms 安检门限与 35s 子进程超时，走 `TimeoutExpired` 兜底字典 |
| 甲·drill_asan_clean（D0004 / R0007，sine_safe） | 36409 | 演练核对「安检净」红，`演练通过=false` |
| 乙·safe 收口安检（R0009，sine_safe） | 37430 | 超时兜底，四闸中内存/安检耗时双红，对齐报跨工况拼接 |
| 乙·旁侧 drill_asan_clean 探针（D0006 / R0012） | 超时 | 旁侧探针自身不净绿（探针有效性核对失败） |
| 乙·drill_asan_clean（D0011 / R0017，sine_safe） | 37570 | 乙路径安检净跑失败 |

超时兜底字典当时**不带 `工况编号`**，于是台账 `evaluate_alignment` 把它判定为「本轮求解/安检跨工况拼接」
（`["本轮求解/安检跨工况拼接"]`），内存灯绑定取到 `工况: null`，连带：

- `甲-细网格弦 五处同轮对齐`、`乙-正弦安全弦 五处同轮对齐` 失败；
- 六个「演练记录带路径标记且可复查」失败——其中还叠加了一个**真实产品缺陷**：
  `Round.finalize` 先做对齐判定（此时摘要文本尚未按最终结论重建）再生成摘要，
  导致当轮 `alignment.对齐=False` 被冻结进演练记录的 `同轮对齐` 字段。

另有一个**验收脚本时序断言缺陷**：路径乙污染探针点（仅跑完切入用的 D0005 energy）
就要求乙路径四项演练全覆盖（`all(required_b_cover.values())`），必然失败；
当时探针时刻的真实不变量（乙记录全为路径乙、旁侧恰 2 条、energy 仅 D0005、
不含 hot_cfl/asan_clean）其实成立。

## 二、环境根因：依赖准备风暴与验收跑抢 CPU/内存

本机仅 3378MB RAM / 8 核，当时 load average 达 **20+**（13:13 时 available 约 1590MB、swap 已用约 283MB）。
主要挤占源是 Playwright Chromium 依赖准备脚本 `/tmp/pw_setup3.sh` 的逐包校验阶段：

- 对 235 个候选包**串行**执行 `apt-cache show`，每次全量解析约 19MB 的 apt 索引，
  单核占用约 80%，持续 40 分钟以上（`/tmp/pw-pkgs3.txt` 12:42 生成，
  `/tmp/pw-pkgs3-valid.txt` 13:24 才写完 235/235）；
- 该风暴与 13:08–13:18 的绿跑完全重叠，ASan 插桩二进制在 CPU 饥饿/调度抖动下
  出现约 **500 倍**墙钟放大（2026-12-11 13:52 机器空闲时实测同一二进制：
  ASan 版 sine/pluck/fine 墙钟分别 0.090/0.051/0.053 秒，`AddressSanitizer` 零报告，三门全过）。

12:18 的首次绿跑（`partial-run-20261211-1218-crash/`）则是另一类环境事故：
冷构建无并行度上限，多个 cc1plus 并发诱发 ENOMEM，构建/扫描抖动中断验收。

## 三、修复与处置（不放宽任何用户门槛）

1. **真实产品缺陷修复** —— `backend/app/ledger.py` `Round.finalize` 改为两遍顺序：
   先用占位结论生成摘要 → 判定五面对齐 → 用真实对齐结论重建 18 行摘要 → 重算摘要指纹 → 再判定对齐；
   `build_summary_lines(..., alignment_ok=None)` 支持占位。冒烟验证纯求解轮与演练轮
   `alignment.对齐=True`、演练记录 `同轮对齐 is True`、记录 round_id 与轮次号一致、
   `summary_lines` 与 `bundle()["摘要"]["文本"]` 严格同文。
2. **超时/启动失败字典补全 `工况编号`** —— `backend/app/workspace.py`
   `_run_bin` 的 `TimeoutExpired` 与 `OSError` 两个兜底分支都以
   `"工况编号": case_id` 开头，消除超时轮被误判跨工况拼接。
3. **验收脚本断言时序修正** —— `scripts/evidence/run_green.py` 探针 2 改为只核对探针时刻
   的口径隔离不变量，不再要求乙四演练提前跑完。
4. **构建/扫描韧性**（1218 事故后已在）：CMake 并行度封顶默认 2（`WAVECAGE_BUILD_JOBS`）、
   源码指纹 rglob 3 次重试 + `__scan_error__` 降级、configure/build 超时、GET 客户端重试。
5. **取证流程纪律**：终止 pw3 风暴（注意 `pkill -f` 模式会匹配执行命令自身的外层包装，
   改用字符类模式或按 PID 终止）；改写高效准备脚本 `/tmp/pw_setup4.sh`
   （复用已校验 209 包名单、尾部一次批量 `apt-cache show`、一次批量 `apt-get download`
   + 逐包 fallback、统一解包到新前缀 `~/pw-root3`）；
   **绿跑与浏览器核对只在机器安静时单独运行，期间不并发 apt/dpkg/playwright 下载。**
6. **限值原样保留**：求解 15000ms、安检 30000ms、子进程超时 = 门限 + 5s，均未放宽。
   本目录中的 36–46s 记录是环境挤占的实测证据，不是门限设置问题。

## 四、后续验证轨迹

- 第 3 次绿跑 `20261211-133641`（日志 `/tmp/run-green3.log`，产物在规范位与
  `evidence/green/green-sample-20261211-133641.*`）：三项修复生效，
  核对升至 **125/131**，仅剩 6 项失败，全部属于 13:37–13:40 残余挤占窗口内的
  ASan 超时同族（甲-pluck 43644ms、甲-fine 42420ms、甲 D0004 41960ms）；
  13:41 起 ASan 调用恢复到 117ms / 146ms，路径乙全部核对通过。
- 第 4 次绿跑在确认负载回落、三个 ASan 二进制空闲实测 50–90ms 后单独启动，
  结果以 `evidence/green/green-sample-latest.*` 与 `ACCEPTANCE-REPORT.md` 为准；
  红态样本 `evidence/red/red-sample-20261211-120201.*`（12:02）早于一切绿态样本。

## 五、本目录文件索引

- `ACCEPTANCE-REPORT-FAILED-130807.md`：当次失败验收报告（108/131）。
- `green/green-sample-20261211-130807.json/.md`、`green/green-sample-latest-FAILED-130807.*`：
  完整绿态样本结构（含核对账本 131 项、全部 HTTP  exchanges 之外的轮次/演练/班次数据）。
- `green/http-exchanges-20261211-130807.json`：当次全部 HTTP 交换记录（约 2.5MB）。
- `archives/path{A,B}-{safe,pluck,fine}-20261211-130807.json`：六工况当轮完整档案。
- `drill-records/drills-path{甲,乙}-20261211-130807.json`：甲乙各四演练台账摘录。
- `summaries/path{甲,乙}-summary-20261211-130807.txt`：两路路径摘要文本。
- `ledger-130807/`：当次运行结束时的台账副本（`ledger-events.jsonl` 649KB、
  `drill-records.jsonl`、`ledger-state.json`，seq 17），可复查超时轮与演练冻结字段的原始状态。
- `logs/run-green2.log`：核对失败明细；`logs/green-server-13040.log`：被测服务访问日志。
- `manifest-130807.json`：本事故目录在 13:34 冻结时的清单（sha256_16）。
