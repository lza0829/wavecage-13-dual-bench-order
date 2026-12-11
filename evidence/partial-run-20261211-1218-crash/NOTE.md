# 部分运行留存：20261211-121804 绿态脚本首次运行（中止）

- run_green.py 于 12:18:04 启动；路径甲两工况档案与甲路径四演练记录均真实落盘（本目录）。
- 12:25:19 脚本在路径甲结束后的 `GET /api/status` 收到 500：
  `workspace._build_fingerprint` 的 `Path.rglob` 扫描 `/workspace/cpp/include/wavecage`
  时抛 `OSError: [Errno 12] Cannot allocate memory`（当时机器 3.4GB 内存、8 核，
  首轮冷构建使用 `cmake --build -j`（无并行上限）且与 apt 依赖闭包计算并发，负载约 22-28）。
- 该次运行未进入路径乙、未生成绿态样本/清单/报告，故这些文件**不是**验收结论，仅作故障取证。
- 已修复：构建并行度上限改为 `WAVECAGE_BUILD_JOBS`（默认 2）；指纹扫描重试+降级；
  取证 Client 对 GET 5xx/瞬时连接错误重试；run_green 增补 pluck_safe（轻拨安全弦）档案。
- 完整双路径验收以更晚时间戳的 green-sample-* 为准。
