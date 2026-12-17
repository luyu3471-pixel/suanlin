# Python 部署与历史实验入口

[返回工程首页](../../README.md) · 所有命令从仓库根目录运行。局域网部署请先限制防火墙访问范围，使用脱敏样本，共享令牌只交给可信操作员。

## 本机启动

需要 Python 3.10+，核心系统仅依赖标准库，无需 pip install。在本目录运行：

```powershell
python launch.py --scheduler rules
```

浏览器自动打开 http://127.0.0.1:8765。默认两个节点是同机工作进程。网页可创建任务、查看结果、下载脱敏 ZIP 和导出 CSV；按 Ctrl+C 关闭服务及工作进程。

`start.bat`、`start_lan.bat` 使用默认 Qwen 模式；没有模型时用上面的规则命令。图文步骤见 [操作手册](../../操作手册.html) 或 [文字手册](../../docs/平台操作手册.md)。

## A/B 双机部署

A 运行协调器、网页、本地模型，也参与执行；B 只执行任务，无需模型。

1. A 先启动已有 Qwen 服务，默认接口 `http://127.0.0.1:8086/v1`，模型别名 `qwen3.5-9b`。项目不包含模型、llama-server 或 Python 运行时。
2. A 双击 `Start-A.cmd`，默认一个四槽节点。配置来自 `settings.json`。
3. 将 A 的 `.local/runtime/access_token` 通过可信方式复制到 B 项目根目录，保存为 `token.txt`。
4. 在 B 的 `settings.json` 中，将 `coordinator_url` 改为 A 的实际局域网地址，再双击 `Start-B.cmd`。
5. 在 A 的“算力节点”页核实 B 的设备及来源后，点击“设为可信”。远程节点默认不可信。

原部署记录的模型启动模板如下，路径与参数需匹配实际安装：

```powershell
llama-server.exe -m "模型完整路径/Qwen3.5-9B-Q6_K.gguf" --host 127.0.0.1 --port 8086 --alias qwen3.5-9b --gpu-layers all --ctx-size 16384 --parallel 2 --reasoning off --jinja
```

检查配置：`python package_launcher.py A --check` 或 `python package_launcher.py B --check`。启动器找不到 Python 时，可设置 `SUANLIN_PYTHON` 为解释器完整路径。A 修改端口后，B 的协调端地址需同步修改。关闭时按 Ctrl+C，等待工作进程退出。

规则模式双机也可直接启动：

```powershell
# A：接受局域网连接，一个本机四槽节点
python launch.py --host 0.0.0.0 --workers 1 --concurrency 4 --scheduler rules

# B：替换为 A 的实际 IP，令牌取自 A 的 .local/access_token
python -m suanlin.worker --coordinator http://192.168.1.100:8765 --token-file token.txt --name 办公室节点B --id office-b --concurrency 4
```

## 配置与数据

- `settings.json` 保存地址、端口、并发、模型名称及接口，迁移机器时修改地址。
- `launch.py` 默认数据目录为 `.local/`；A/B 启动器使用 `.local/runtime/`。自定义 `--data-dir` 时，从实际目录取令牌。
- `--port 8766` 可换端口，`--workers 0` 可只使用远程节点；每个进程需有独立节点 ID。
- 直接启动时，`SUANLIN_SCHEDULER_URL`、`SUANLIN_SCHEDULER_MODEL` 可配置模型接口与名称。
- 模型异常或预算不足会回退到规则；取消为检查点协作式取消，可能延迟响应。
- HTTP 与共享令牌面向可信实验网；令牌持有者具有管理权限。数据库、令牌、业务输入不进入公开包。

## 实验与交付材料

网页“对比实验”读取 `results/simulation_summary.json`。这是历史离散事件仿真，30 个种子、每次 240 项、四种策略、三类假设条件，不含 Qwen 或真实网络测量。需要重现时运行：

```powershell
python experiments.py --output .local/simulation
```

该命令生成汇总和逐任务 CSV。历史双机结论及限制见 [测试与验证报告](../../docs/测试与验证报告.md)。

`delivery/` 保留正式 PDF、答辩 HTML、视频及交付清单，材料仍基于 2.4.1，不能视作当前代码的新验收。用途与打包见 [交付与提交指南](../../docs/交付与提交指南.md)。模型与素材来源见 [第三方声明](../../docs/AI使用与第三方声明.md)。
