# 调度诊断接口与策略

[验收数据](README.md) · [成本模型](../../suanlin/costs.py) · [分派记录](../../suanlin/decisions.py) · [租约](../../suanlin/leases.py) · [批次比较](../../suanlin/planning.py)

## 调用

沿用原服务的浏览器会话或 Authorization Bearer 认证。调度诊断需要与任务详情相同的访问权限。以下命令只读自己的环境，不把令牌写入网址。将任务 ID 替换为工作台中的值。

```powershell
$headers = @{Authorization = 'Bearer ' + (Get-Content -Raw .local/access_token).Trim()}
Invoke-RestMethod -Headers $headers -Uri 'http://127.0.0.1:8765/api/tasks/任务ID/trace'
```

| 接口 | 新增能力 |
| --- | --- |
| POST `/api/tasks` | policy 新增 `shortest` 和 `adaptive`，原有策略保留。网页与日志 CLI 默认 smart。省略 policy 时，原 API 仍按协调器是否启用模型选择 ai 或 smart。 |
| GET `/api/tasks/{id}/trace` | 返回 id、status、policy、created_at、finished_at、trace。排队时附带 dispatch 和当前候选。无执行记录时 trace 为空数组。未知任务返回 400，未授权返回 401。 |
| GET `/api/tasks/{id}` | 任务详情增加已有的尝试记录和排队候选，保留业务结果与原有字段。 |
| GET `/api/status` | 新增 activity。timeline 包含执行中及最近 80 次结束的记录，waiting 展示最早提交的 8 个等待任务，issues 展示最近提交的 8 个失败或曾重试的任务，issue_count 为总量。任务列表不携带完整追踪。 |

专用追踪接口仅返回诊断字段。公开记录不复制任务正文、节点会话、访问令牌、租约值、原始执行错误或模型原始响应。任务详情仍用于查看业务结果，不能当作脱敏诊断导出。任务和记录保存在现有本地 SQLite 中。旧数据不补造历史尝试。

## 字段与计时

- 每次成功领取生成一个 attempt，保留 worker、从 0 开始的逻辑 slot、start、end、state 和候选列表。逻辑槽代表协调端的并发名额。网页从 1 开始显示。状态包括 running、completed、expired、error、cancelled、restart。取消时间为协调器确认时间，执行端可能稍后才停止。
- start、end、created_at、finished_at 为协调端 Unix 秒。actual_ms 为本次分配到闭合的时间，actual_compute_ms 为执行端报告的计算耗时。成功时 error_ms 等于实际占用减 predicted_ms。分配到回收的时间包含心跳丢失后的等待，不能当作 CPU 时间。
- candidates 中 node 与 mode 来自注册。excluded 标明离线、暂停、未获信任、不支持、内存不足或非指定节点。bandwidth_mbps 是配置值，rtt_ms 是执行端报告的 HTTP 往返平滑值，启动前期使用默认值。
- 对可用节点，queue_ms 表示虚拟槽排队预测。transfer_ms 由任务负载字节数与配置带宽换算，compute_ms 含资源压力和 1.15 系数，overhead_ms 取历史额外开销与 RTT 较大值。finish_ms 为以上估计之和，服务部分最低 1 ms。predicted_ms 只预测分配后的服务。传输及排队分项未独立实测。
- source、reason、model_ms 记录决策来源、原因与模型批次耗时。等待预算超时时用已等待时长，未调用时为 0。同一批耗时不可按任务累加。baseline_ms 与 proposal_ms 在完成自适应批次比较时提供，单位为毫秒。推理中被废弃且未分派的草案不算执行尝试。

## 策略选择

1. 信任、节点能力、在线状态、暂停与内存限制先于调度打分。最短队列依据活跃和虚拟预留数除以容量选点。旧 smart 选择预计最早完成的节点，同一任务的超期惩罚对完成时间单调递增，不改变候选排序。截止时间仍影响任务队列和批次规划。
2. 仅显式启用 `python -m suanlin.log_job example.log --policy adaptive` 时，10 MiB 以内的文本走客户端直接扫描，返回 route=local_scan，无协调器记录。该上限取自 P0 已计时的最大直接扫描优势样本，未证明是真实盈亏平衡点。大文件仍走有界分片与聚合。API 提交始终保留任务记录。
3. 自适应分派优先在预计最早完成时间加 18 ms 且未超期的范围内选空闲节点，优先同机。没有满足条件的空闲节点时取预计最早完成。18 ms 由 P0 的 10 MiB 同机数据推导，(2280.314 − 1299.845) / 54 约为 18.16 ms，作为经验容差。此值包含协调及持久化等开销。
4. 自适应仅在有至少两个合格节点、最短服务时间和截止余量均能覆盖模型耗时估计加容差时考虑模型。保留原滚动规划器，模型耗时初始取 5 秒，之后按调用更新。保持显式 ai 与 adaptive 批次分离。
5. 先用相同任务与初始槽位分别回放规则和模型，后者加入实际规划耗时。优先减少超期数。超期数相同则要求整批完成至少改善超过 18 ms。提交前按最新节点重算。无效方案、超时、节点变化、收益不足等回退规则。规则执行无需模型服务。模拟模型单测只验证选择逻辑。
