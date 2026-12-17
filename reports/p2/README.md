# P2 部署与故障恢复验收

[工程首页](../../README.md) · [三分钟演示](demo.mp4) · [样例输入](../../examples/office.txt) · [演示记录](compose.json) · [独立复跑](acceptance.json)

## 三分钟演示

视频使用同机 Compose 演练的工作台截图、运行记录、图解、中文字幕和本地合成旁白。时间轴经过剪辑，实际执行时长以记录为准。甲、乙分别对应 `worker-a` 和 `worker-b`。

| 播放位置 | 可核对的证据 |
| --- | --- |
| 00:00 | 单机部署图与 8 行合成日志。正常命令行提交产生一个分片。 |
| 00:40 | 独立故障环境提交相同内容，任务 `4e9afeaad0d4` 被 A 领取。 |
| 01:00 | 停止 A 容器，恢复 B 接单。节点离线和租约到期是两个事件。 |
| 01:40 | [工作台](recovery.png)保留同一任务的两次尝试，先过期再完成。 |
| 02:00 | 逐字段对照直接扫描，异常位于第 2、4、8 行，日志响应时间 P95 为 980 ms。 |
| 02:20 | [P1 独立评估](../p1/README.md)比较策略，[P0 基准](../p0/README.md)比较直接扫描与分发。 |

## 从干净目录复跑

先检出工程分支，进入仓库根目录。Python 3.10+ 只用标准库，Docker 需可运行 Linux 容器且 Compose 支持 `up --wait`。首次构建需能获取 [Dockerfile](../../Dockerfile) 固定摘要的 Python 镜像。使用 Docker Desktop 时先启动引擎。

```sh
docker compose config --quiet
python -B -m tools.p2_accept
python -B -m unittest discover -s tests -v
python -B -m tools.verify_p1
```

[自动演练](../../tools/p2_accept.py)使用随机命名的项目和本机临时端口。每次运行会写入 `tmp/compose.json`。只有检查成功且本次容器、卷、网络已清理后才输出 `PASS`。强制结束进程可能留下资源，可按输出中的项目名核对 `docker compose ls -a`。

1. **普通部署**使用[基础配置](../../compose.yaml)。协调器通过健康接口检查，节点须在协调器处在线且主机名匹配。首次接入的容器节点默认不可信。授权工具要求只有预期的两个在线节点，且上报连接来源与容器 DNS 匹配。
2. **持久化**先核对命令行合并结果与直接扫描一致，再执行 `down` 并重新启动。沿用原令牌读取同一任务，逐字段比较重建前后的分片结果。数据库保存分片的计数与延迟样本，最终全局分位数由客户端计算。
3. **故障恢复**在另一组容器中叠加[故障配置](../../compose.fault.yaml)。仅在该配置下，A 领取后延迟计算 90 秒，留出可控停机窗口。暂时暂停 B 接单，直接提交一个完整日志任务，确认 A 正在执行后停止 A 并恢复 B 接单。观察 A 离线、旧租约过期、B 完成。要求同一任务恰好两次尝试，恢复后完整摘要与直接扫描一致。
4. **判断范围**为单机两个单槽容器、规则策略、单个合成样例。一次演练不能估计故障恢复的耗时分布。25 秒是每次续约后的有效期，检测周期与最后一次心跳会影响实际等待时间。

## 手动部署和停止

日常启动使用[首页命令](../../README.md#docker-compose)。端口冲突时，PowerShell 先执行 `$env:SUANLIN_PORT='8766'`，在同一终端运行 Compose，浏览器访问 `http://127.0.0.1:8766`。容器内的协调器端口仍为 8765。用 `docker compose ps` 查看健康状态，使用 `docker compose logs --tail 60 coordinator worker-a worker-b` 排查启动问题。

```sh
docker compose down
```

该命令停止服务并移除容器及默认网络。数据卷 `data` 存储 SQLite 和原始令牌，仅协调器挂载。凭据卷 `credentials` 供执行节点只读挂载。再次使用相同的项目名启动会复用这些卷。请勿把数据卷、令牌、含业务内容的导出或本机数据库上传到 GitHub。

容器使用非 root 用户，端口仅发布到宿主机回环地址。容器网络上的共享令牌仍具管理能力，来源核对不能替代身份认证。该示例没有 TLS、租户隔离或协调器高可用。实际局域网与 Qwen 的可选接入见 [Python 部署](DEPLOY.md)。

## 工程贡献与取舍

以下按 Git 作者 `huzhouquan` 的工程分支提交归纳，开发、验证脚本和文档由 Codex 辅助。原型、竞赛材料和历史双机实验沿用团队成果，分工与来源见[历史声明](../../docs/AI使用与第三方声明.md)。

| 可追溯的工作 | 取舍和验证 |
| --- | --- |
| [P0 分片与租约](https://github.com/luyu3471-pixel/suanlin/commit/4371b7efcff752012bafda9508c48c2996bf736e) | 对分片去重并按序合并，保留完整延迟样本换取精确 P95。检查过期回报与重排，覆盖 1、10、100 MiB 输入。 |
| [P1 调度诊断](https://github.com/luyu3471-pixel/suanlin/commit/65b64e15cfe2d1db3d6465f5ecd6a1e13a73c833)与[成本校准](https://github.com/luyu3471-pixel/suanlin/commit/934daae7369f9154308dd7d526753babcf8b4e16) | 记录每次选择、预测和实测。分组估计后用独立种子评估，保留轮询表现更好的场景。 |
| [P1 工作台](https://github.com/luyu3471-pixel/suanlin/commit/1c518b89df0de1d105c1a84063389bf1815ee68d) | 以任务 ID 关联槽位时间线和重试轨迹，帮助分辨排队、计算和租约等待。 |
| [P2 容器部署](https://github.com/luyu3471-pixel/suanlin/commit/f6e4612f09964eb5465c25ccb0d88690b0baedbc)与[持久化回归](https://github.com/luyu3471-pixel/suanlin/commit/ca02c88144172df128343648c798e77e39548647) | 保留标准库启动路径，使用隔离容器验证持久化与故障重试。单机可复现，跨机网络收益还需实测。 |

## 本地验收记录

2026-12-17，Windows，宿主 Python 3.10.2，Docker Engine 29.7.2，Compose 5.4.0，Linux 容器 Python 3.11.18。干净检出的部署代码为 `ca02c88`。演示录制早于增加容器重建断言，独立复跑包含该断言。两份记录保留各自的任务 ID，输入 SHA-256 相同。

[98 项回归](tests.txt)通过。P1 校准、配对、独立评估各复核 648 项，使用仓库内的固定数据。工程版真实双机与 Qwen 仍待测。阶段提交、GitHub Actions 和限制统一记在[计划书](../../ROADMAP.md)。
