# 算邻 · 局域网任务调度与日志分析

把一份日志分给多台电脑处理，有两个值得先回答的问题。执行节点中途掉线，汇总还能与本地扫描一致吗？加上分片、排队和传输，分发究竟能省多少时间？

**当前结论**　同机容器演练中，接替节点完成了原任务，摘要逐字段一致。对于实测的 1 MiB 和 10 MiB 合成日志，直接扫描最快。工程版保留本地路径，并提供可追踪的分布式执行路径。

[三分钟演示 MP4](reports/p2/demo.mp4) · [故障复现实验](reports/p2/README.md) · [调度评估](reports/p1/README.md) · [阶段交付记录](ROADMAP.md)

![节点失联后，同一任务的两次执行记录](reports/p2/recovery.png)

## 快速启动

在工程分支根目录运行。以下两种方式任选一种，都使用规则调度，无需 Qwen。

```sh
git clone -b engineering/roadmap --single-branch https://github.com/luyu3471-pixel/suanlin.git
cd suanlin
```

### Python 3.10+

仅需标准库。第一个终端运行以下命令，浏览器自动打开 [本机工作台](http://127.0.0.1:8765)。

```sh
python launch.py --scheduler rules
```

第二个终端在同一目录提交[示例日志](examples/office.txt)。查看输出和工作台中的执行节点，完成后在第一个终端按 Ctrl+C。

```sh
python -m suanlin.log_job examples/office.txt
```

### Docker Compose

需要支持 `up --wait` 的 Docker Compose 和 Linux 容器。默认只在本机发布 8765 端口。先确认两个执行节点都来自这次部署，再运行授权命令。

```sh
docker compose up --build -d --wait
docker compose ps
docker compose exec -T coordinator python -m tools.container_runtime trust
docker compose exec -T coordinator python -m suanlin.log_job examples/office.txt --token-file /keys/access_token
```

两种方式应得到 **8 条记录、3 条异常，日志响应时间 P95 为 980 ms**。这是样本中记录的业务延迟。调度耗时请查看任务详情。

浏览器要求登录时，在私密终端运行 `docker compose exec -T coordinator cat /keys/access_token`，将令牌填入本机工作台。避免录屏或分享输出。结束时执行 `docker compose down`，数据库和凭据卷保留。换端口、健康检查和数据边界见[部署验收](reports/p2/README.md)。

## 一份日志如何完成

```mermaid
flowchart LR
    CLI["命令行 · 按行切片"] -->|HTTP| C["协调器 · 队列与租约"]
    UI["浏览器 · 任务追踪"] <--> C
    C <--> DB[("SQLite")]
    C --> S["资格过滤与调度"]
    S -. 可选 .-> M["本地 Qwen"]
    C <-->|领取 / 续约 / 交回| A["执行节点 A"]
    C <-->|领取 / 续约 / 交回| B["执行节点 B"]
    C -->|分片结果| R["客户端按序合并"]
```

- [日志客户端](suanlin/log_job.py)按行切分 UTF-8，限制在途窗口，以作业、序号和摘要校验分片。合并时保留原始行号，用所有延迟样本计算全局分位数。
- [调度器](suanlin/scheduler.py)先检查能力、信任与可用性。[成本估计](suanlin/costs.py)和[分派记录](suanlin/decisions.py)解释候选节点、预测耗时、选择与回退。自适应策略可选，日志 CLI 的 `--policy adaptive` 对不超过 10 MiB 的文件直接本地扫描。
- [执行节点](suanlin/worker.py)主动领取任务并续约。[工作台](web/app.js)按槽位显示等待、执行与重试，支持查看[任务轨迹接口](reports/p1/API.md)。

## 停掉正在执行的节点

安装 Python 和 Docker 后，在仓库根目录运行以下命令。脚本自行创建两个临时 Compose 项目，结束后清理本轮资源。

```sh
python -B -m tools.p2_accept
```

[验收脚本](tools/p2_accept.py)先验证正常提交与重建后的数据，再让 A 领取任务并停止其容器。心跳消失后，协调器等到[租约](suanlin/leases.py)到期才重新派发。B 取得新租约并完成任务。[协调器](suanlin/store.py)拒绝旧租约的迟到回报。允许重复计算，因此有外部副作用的任务需要单独设计幂等机制。

## 哪些场景值得分发

以下均为 Windows、Python 3.10.2、同机两个单槽执行进程、回环 HTTP、合成日志。固定组仅使用其中一个节点。每组预热一轮，表内为正式轮次的整批中位耗时，越低越好。

| 日志扫描 · 每种方式 5 轮 | 直接扫描 | 固定单节点 | 双进程轮询 | 双进程规则 |
| --- | ---: | ---: | ---: | ---: |
| 1 MiB | 0.130 s | 0.525 s | 0.307 s | 0.289 s |
| 10 MiB | 1.300 s | 4.143 s | 2.493 s | 2.280 s |

[P0 数据](reports/p0/bench.json) · `05302e1` · [输入与计时方法](reports/p0/README.md)。双进程规则比固定单节点更快，仍未抵消相对直接扫描增加的开销。

| 已提交的任务 · 每策略 6 轮 × 6 项 | 固定单节点 | 轮询 | 预计最早完成 | 自适应 |
| --- | ---: | ---: | ---: | ---: |
| 轻任务 | 216.2 ms | **109.9 ms** | 122.5 ms | 132.0 ms |
| 重任务 | 413.4 ms | **228.6 ms** | 248.4 ms | 245.1 ms |
| 混合截止时间 | 299.8 ms | 197.6 ms | 202.6 ms | **181.8 ms** |

[P1 独立数据](reports/p1/evaluation.json) · `934daae` · [全部六种配置、范围与按时率](reports/p1/README.md)。这里比较已提交任务的分派，输入与上表不同。混合组自适应耗时最低，轻、重组轮询最低。样本有限，保留可选策略。AI 请求组全部回退，无法据此判断模型收益。

## 复现与局限

```sh
python -B -m unittest discover -s tests -v
python -B -m tools.p0_bench --sizes 1 10 --rounds 5 --fault --output .local/bench.json
python -B -m tools.p1_bench --seed 94700 --rounds 6 --output .local/evaluation.json
python -B -m tools.verify_p1
```

最后一条命令复算仓库内的 P1 数据。复现当时的精确代码请使用各报告记录的提交。[CI 配置](.github/workflows/p0.yml)覆盖 Windows、Linux、归档跨平台对比和容器故障恢复。

- 仅用于可信实验网。HTTP 明文传输，持有共享令牌即可管理系统。日志正文和异常样例可能含敏感信息，请用脱敏副本，勿暴露到公网。
- 协调器与 SQLite 是单点。命令行父进程退出后不能断点续跑，精确分位数需要保留延迟样本。当前工程版的真实双机、Qwen 和生产负载尚待验证。
- [工程贡献与取舍](reports/p2/README.md#工程贡献与取舍) · [双机与可选模型部署](reports/p2/DEPLOY.md) · [历史 2.5.0 实测](reports/single-dual-comparison/)
- [原竞赛交付材料](delivery/)沿用 2.4.1 的答辩版本。[交付指南](docs/交付与提交指南.md)与[AI 使用声明](docs/AI使用与第三方声明.md)单独保留。网页中的仿真也与以上实测分开。
