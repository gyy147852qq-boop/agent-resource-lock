# 故障排查（TROUBLESHOOTING）

## `RESOURCE_BUSY ...` 退出码 75

**含义**：资源额度不够，或前面有人在排队（FIFO），而这次调用要么没加 `--wait`，要么等待超时。

**怎么办**：

1. `reslock status` 看是谁在占用、占用多久了、需求是多少；
2. 不紧急就先做别的（不占资源的）工作，稍后带 `--wait` 重试：

   ```powershell
   python -X utf8 <skill>\scripts\reslock.py run -p blender-light --label "xxx" --wait 1800 -- <cmd>
   ```

3. 只是一次轻量预览，考虑换更小的档位（`blender-light` / `light`），而不是等待 `blender-render`；
4. **不要**杀掉 `status` 里看到的其他进程，也不要手动删 `leases\` 下的文件。

## `WAITING resource busy: ...` 一直不动

**含义**：已登记排队票号，正在等当前占用者释放。`reason` 会写明是谁占着。

- 看 `status` 的 `LEASES`：`run` 租约显示 `pid <n> alive`。如果那个 pid 还在，说明对方任务确实在跑；如果对方卡死，请由用户决定是否结束那个任务（不要代劳）。
- 等太久（比如超过预期 2 倍时间）可以先 Ctrl-C 中止自己的等待，票号会自动撤销，稍后再来。

## 等待超时后立刻再试还是忙？

检查是不是 `ram` 不够：例如机器 8 GB 内存时默认 `ram` 容量约 4096 MB，而 `blender-render` 预设申请 `ram=4096` 占满全部预算。`status` 的 `RESOURCES` 区能看到每个池的 `used/capacity`。可以：

- 用更小的预设（`blender-light`）；
- 或修改 `config.json` 里的容量/预设（`reslock config` 可查看路径）。

## `requested cpu=... exceeds capacity ...`（退出码 2）

请求量超过配置容量。要么降低请求（`--need cpu=50`），要么编辑 `config.json` 提高 `capacity`。注意 `-p blender-render` 本身就含 `cpu=100`，不要再叠加 `--need cpu=200`。

## `reslock: config is not valid JSON: ...`

`config.json` 被改坏了。用 `reslock config` 看路径，修正 JSON 语法；或者直接删掉它——下次运行会按本机物理内存重新生成默认配置（已有租约文件不受影响）。

## `could not acquire state mutex: ...` / `Another process may be stuck`

状态互斥目录 `.mutex` 无法获取（默认等 15 秒）。通常是有另一个进程在临界区里卡住（极少见）或目录被杀后残留。

1. 先 `reslock doctor` 看 `mutex dir exists: ... (stale=True/False)`；
2. 若显示陈旧（pid 已死或存在超过 30 秒），再运行任意一次 `status`/`reap` 就会自动清理；
3. 极端情况手动删除状态目录里的 `.mutex` 文件夹（先确认没有任何 reslock 进程正在运行）：

   - Windows：`Remove-Item "$env:LOCALAPPDATA\AgentResourceLock\.mutex" -Recurse -Force`
   - Linux/macOS：`rm -rf ~/.local/state/agent-resource-lock/.mutex`

**永远不要**为了“解锁”而删除整个 `leases` 目录或杀掉所有 python 进程——那可能把别的任务的锁一起清掉。

## 任务结束后锁好像还在 / `status` 里有 stale

`run` 模式：包装进程已消失的租约会有最长 3 秒宽限，之后被自动回收；`status` 里显示 `N stale; run reslock reap` 时执行 `reslock reap` 立即清理。

手动 `acquire` 模式：不会自动感知任务结束，要自己 `release <id>`，否则等到 `heartbeat_at + ttl`（默认 10 分钟）才过期。所以**优先用 `run`**。

## 机器重启 / 断电之后

- `run` 租约：原 pid 不存在，下一次任何操作立即回收（3 秒宽限）；
- 手动租约：等到 TTL 过期；想立即释放可以 `reslock reap`；
- 残留 `.tmp` 文件：`doctor` 会统计数量，不影响功能，可手动清理。

## PowerShell 下中文参数乱码 / 输出乱码

- 调用时加 `-X utf8`：`python -X utf8 reslock.py ...`；脚本自身也会在启动时把 stdout/stderr 设为 `errors="replace"`，不会因编码异常崩溃。
- `--label "中文"` 在 PowerShell 7 中正常；Windows PowerShell 5.1 里请确保 `$OutputEncoding` / 控制台代码页为 UTF-8，或者标签用英文也能正常工作。
- 状态 JSON 使用 `ensure_ascii=False` 输出 UTF-8，读取方请按 UTF-8 解码。

## 我明明没占用，为什么说 CPU/RAM 被占？

`status` 的 `RESOURCES` 区会列出每条占用者的 `lease id(标签)`，对照 `LEASES` 区看 pid 和命令。可能是：

- 另一个任务/会话正在跑 `run`，它确实算“在用电脑”；
- 某个手动租约没释放（`mode=lease`），看 `expires in` 还剩多久；
- 一个已经死掉但还在 3 秒宽限内的 run 租约，稍等再试。

## 想确认工具本身是否正常

```bash
python3 scripts/reslock.py doctor
```

输出 `overall: OK` 即状态目录可写、配置合法、无卡住的互斥目录。也可以跑测试套件：

```bash
python -m unittest discover -s tests -v
```

## 与其他工具/包装器共存

- 本机的 GodotGuard（隐藏 Godot/Blender 窗口的包装器）、`ghide` / `bhide` 等照常使用，把原命令整体放在 `reslock run ... -- <原命令>` 的 `--` 后面即可；reslock 不改变环境变量、工作目录或 stdio。
- 如果命令本身用 `--` 传参数（例如 `godot -- --foo`），所有 `--` 后面的内容原样透传，reslock 只在第一个 `--` 处停止解析自己的参数。
- 多条 shell 管道 / 重定向请写进脚本或用 `cmd /c`、`powershell -Command` 包起来再交给 `run`，确保整组进程都在租约生命周期内。