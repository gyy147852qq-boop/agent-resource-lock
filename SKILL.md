---
name: agent-resource-lock
description: 多任务共享一台电脑时的资源排队锁（reslock）。当你准备运行会长时间吃满 CPU、GPU、内存或磁盘的重型命令（Blender 渲染、Godot 录屏/导出、Unity 构建、编译、视频转码、模型训练/推理、批量截图等），或用户提到多个任务抢 Blender、电脑卡顿、资源冲突、排队、reslock 时使用：先用 reslock 取租约再执行，任务结束自动释放，避免豆包工作的多个任务互相挤兑把电脑卡爆。
---

# Agent Resource Lock（reslock）

## 为什么需要它

豆包工作里的多个任务 / 会话各自独立、记忆不相通，但**共用同一台电脑**的 CPU、GPU 和内存。没有协调时，两个任务同时各起一个 Blender 渲染（或一个 Godot 录屏 + 一个 Unity 构建），线程瞬间被抢满，用户连正常办公都卡住。

reslock 是一把**跨会话、跨进程的文件租约锁**（Python 单文件、零依赖）：

- 重型命令开工前先声明需要的资源（如 `cpu=100,gpu=1,ram=6144` 或一个预设名）
- 额度够 → 立即拿到租约开工；不够 → 自动**先来后到（FIFO）排队**或立即返回忙碌
- 命令运行期间由包装进程自动心跳续租；命令结束（无论成败）自动释放
- 任务被强杀 / 断电 / 崩溃 → 租约在数秒到 TTL 内**自动过期回收**，不会留下死锁
- 它从不杀任何进程、从不碰别人的锁 —— 只负责“排队”，不管你具体跑什么

## 硬性规则（跑重型命令前必须遵守）

1. **重活一律用 `reslock run` 包装**：`reslock run -p <预设> --label "<任务-操作>" --wait <秒> -- <原命令>`。不许绕过锁直接起 Blender 渲染 / Godot 录屏 / Unity 构建 / 大规模编译等满负载进程。
2. **不确定忙不忙，先看状态**：`reslock status`（表格）或 `reslock status --json`。
3. **拿到 `RESOURCE_BUSY`（退出码 75）就排队或让路**：加 `--wait` 重试，或先做不占资源的准备工作（读代码、写计划、改配置），稍后再试并向用户如实说明。
4. **绝不杀别的任务的进程、绝不删别的任务的锁**（包括 `Get-Process blender* | Stop-Process -Force` 这类通配强杀）。只操作自己的进程树，只释放自己的 `lease_id`。
5. **不准降级抢跑**：不要因为要排队就改成“我只跑一小会儿应该没事”“偷偷把 `cpu=100` 写成 `cpu=10`”。
6. **标签唯一且一眼能懂**：`--label "ForestHDRP-扩建地形渲染"`、`--label "末日镖局-特战录屏"`，方便 `status` 里看清谁占着资源。
7. 工具自带的隐藏/包装纪律照常遵守（例如本机 GodotGuard 包装器、`-r blender` 之外仍要走原命令）。reslock 只管排队，不替代任何工具自己的约束。

## 脚本位置

本 skill 目录下的 `scripts/reslock.py`（下文用 `$R` 代指；PowerShell 里请用绝对路径）：

```powershell
$R = "<本 skill 目录>\scripts\reslock.py"    # 例如 C:\Users\<你>\...\.user_skills\agent-resource-lock\scripts\reslock.py
python -X utf8 $R status
```

bash / WSL：

```bash
R="<skill-dir>/scripts/reslock.py"
python3 "$R" status
```

## 标准流程

1. **看状态**：`python -X utf8 $R status` —— 看哪些资源被谁占着、有没有人排队。
2. **映射预设**：按下面“预设与映射”挑一个最贴近的资源档位。
3. **包装执行**：

   ```powershell
   python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- `
       blender -b "F:\ForestHDRP\scene.blend" -a
   ```

   脚本会把原命令的退出码原样返回（0–125）。`stdout` 只有子命令的输出；`reslock` 自己的两行提示（`RESLOCK acquired/released ...`）走 `stderr`。
4. **排队中**：`--wait` 期间会打印 `WAITING resource busy: ...` 并说明谁在占用；等到了会自动开跑。等待超时返回 75 并打印 `RESOURCE_BUSY needs=... reason=...`。
5. **等不到时**：不要硬跑。先把不占资源的步骤做完（读文件、改代码、写文档），过几分钟再 `run ... --wait`；同时把阻塞原因告诉用户。
6. **中途要停**：只结束自己发起的这条命令（或直接 Ctrl-C 包装进程）；租约随包装进程消失，最多 3 秒自动回收。

### 跨多个命令持续占用（少用，优先 `run`）

只有“同一个任务要在多个独立命令调用里持续占用同一份资源”时才手动 `acquire`：

```powershell
python -X utf8 $R acquire -p blender-render --label "ForestHDRP-手工烘焙" --ttl 600
# 输出末行：RESLOCK_LEASE_ID=3f2a9c1b04de
# ……干活；每个较长步骤后：
python -X utf8 $R renew 3f2a9c1b04de --ttl 600
# 结束务必释放：
python -X utf8 $R release 3f2a9c1b04de
```

忘了 `release` 时，租约会在 `heartbeat_at + ttl` 后过期回收（默认 600 秒）；`renew` 在 TTL 到期前调用即可续期。

## 资源与预设

资源池（可在 `config.json` 里改，`$R config` 查看路径和内容）：

| 资源 | 默认容量 | 含义 |
|---|---|---|
| `cpu` | 100 | 整机 CPU 份额（百分比）。`100` = 吃满所有核心，`50` = 用一半线程/一半负载 |
| `gpu` | 1 | GPU 槽位。`1` = 同一时间只允许一个吃 GPU 的任务 |
| `ram` | 物理内存的 50%（MB） | 声明峰值内存占用，总和不超过预算（32 GB 机器约 16384） |
| 未定义名字（`-r blender`、`-r unity`） | 独占（1） | 隐式互斥锁：同名资源同一时间只允许一个租约，适合“同一软件只能开一个/同时跑一个就够” |

内置预设：

| 预设 | 需求 | 适用 |
|---|---|---|
| `blender-render` | cpu=100, gpu=1, ram=6144 | Blender 正式渲染 / Cycles / Eevee 动画 / 重型 bake |
| `blender-light` | cpu=50, ram=2048 | Blender 轻脚本、导模型、预览单帧（可与另一份轻任务并行） |
| `godot-render` | cpu=100, gpu=1, ram=4096 | Godot `--write-movie` 录屏、批量引擎内截图 |
| `unity-build` | cpu=100, ram=8192 | Unity `-batchmode` 构建/烘焙 |
| `heavy` | cpu=100, ram=8192 | 通用满负载任务（全量编译、视频转码、训练） |
| `medium` | cpu=50, ram=4096 | 中等构建、增量编译、批处理脚本 |
| `light` | cpu=25, ram=1024 | 轻量检查、跑单元测试、小脚本 |
| `gpu` | gpu=1, cpu=50, ram=4096 | 吃 GPU 但不吃满 CPU 的任务（推理、GPU 渲染预览） |

常用映射：

- `blender -b ... -a`、`-f <帧>`、Cycles/GPU 渲染、大场景 bake → `blender-render`
- Blender 导入/导出/改材质的小脚本、单帧快速预览 → `blender-light`
- Godot `--write-movie`、长时间截图循环 → `godot-render`；普通 `--headless --import` / 跑测试 → `light` 或 `medium`
- Unity 批处理构建 → `unity-build`
- 不确定 → 先 `medium`；明显吃满全机 → `heavy`
- 只想保证“同一软件不同时跑两份” → `-r blender` / `-r unity`（独占锁）

显式需求会覆盖预设里的同名资源：`-p blender-render --need cpu=60` → `cpu=60, gpu=1, ram=6144`。
也可以完全手写：`-r gpu -r cpu=50 -r ram=4096` 或 `--need cpu=100,gpu=1,ram=6144`。

## 命令速查

| 命令 | 作用 |
|---|---|
| `status [--json]` | 资源占用条、活动租约（id/模式/pid/已占用时长/需求/标签）、排队者 |
| `run [需求选项] [--wait 秒] [--ttl 秒] [--timeout 秒] -- 命令...` | 拿锁 → 执行 → 自动心跳 → 自动释放；返回子命令退出码 |
| `acquire [需求选项] [--wait 秒] [--ttl 秒]` | 手动拿锁，打印 `RESLOCK_LEASE_ID=<id>`；默认 TTL 600 秒 |
| `renew <id> [--ttl 秒]` | 续期手动锁 |
| `release <id>` | 释放自己的锁 |
| `reap` | 立即清理过期租约 / 失效排队者（平时会自动回收，一般不用跑） |
| `history [--limit N]` | 最近占用流水（acquired / released / done / expired） |
| `config` | 打印配置文件路径和内容 |
| `doctor` | 自检：状态目录可写、配置有效、残留/过期锁、孤儿临时文件 |

需求选项（`run` / `acquire` 通用）：

- `-p, --preset 名称`：预设，可用逗号写多个（`-p blender-render,light` 会依次覆盖同名资源，一般只用单个）
- `-r, --resource 名称[=数量]`：单项资源，可重复；未配置的名字默认 1（独占）
- `--need cpu=100,gpu=1,ram=6144`：逗号分隔的显式需求
- `--label "文本"`：占用者标签；不写默认是 `<当前目录名>:<命令名>`

`run` 退出码：

| 退出码 | 含义 |
|---|---|
| 0–125 | 原样透传子命令退出码 |
| 75 | `RESOURCE_BUSY`：没拿到资源（非等待模式立即返回，或等待超时） |
| 124 | `--timeout` 到点，子命令进程树已被终止 |
| 126 / 127 | 命令无法启动 / 找不到命令 |
| 130 | 被 Ctrl-C 中断（自己的子进程树已清理） |
| 2 | 参数错误（未知预设、需求超过容量、没有给命令等） |

## 常见陷阱

- **别在 `run` 外层再包一层会抢资源的操作**：`run ... -- python run_slow.py` 里如果又启动大量并行子进程，它们算同一个租约，需求要按总负载写。
- **PowerShell 里 `--` 前面别漏了命令名**：`run -p blender-render -- blender ...` 是对的；如果命令本身要传 `--xxx`，直接写在 `--` 后面即可，`reslock` 不会再解析它。
- **`run` 包装进程存活 = 租约存活**：不要在另一个终端把它当“多余进程”杀掉；确实要停，结束整棵进程树，租约最迟 3 秒后自动回收。
- **共享账本的位置**：Windows 默认 `%LOCALAPPDATA%\AgentResourceLock\`（同机同用户的所有任务共享），其他系统 `~/.local/state/agent-resource-lock/`；可用环境变量 `RESLOCK_HOME` 覆盖。不同 Windows 用户之间的任务不共享同一账本。
- **手动锁不要跨几天**：TTL 默认 600 秒，忘了释放会阻塞别人最多 10 分钟；长时间占用请定期 `renew`，或在任务结束时务必 `release`。
- **锁不是沙箱**：它只约束“遵守规则的进程”。如果用户自己在图形界面里点了渲染，reslock 看不到，`status` 里不会有它。
- 完整协议见 `references/PROTOCOL.md`，故障排查见 `references/TROUBLESHOOTING.md`，多任务示例见 `examples/usage.md`。

## 安装 / 分发

- 本 skill 目录通常已经放在 agent 的 skills 目录下（如 `<workspace>/.user_skills/agent-resource-lock/`）。
- 新机器：把整个 `agent-resource-lock` 目录复制进 skills 目录即可，或运行 `install.ps1`（Windows）/ `install.sh`（类 Unix）。
- 要求：Python 3.8+，无第三方依赖；Windows / Linux / macOS 均可用。
- 公开仓库：https://github.com/gyy147852qq-boop/agent-resource-lock