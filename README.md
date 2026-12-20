# Agent Resource Lock（reslock）

> 给多任务、多会话的 AI Agent 用的一把**跨进程资源排队锁**：Blender、Godot、Unity 这些重型软件不再被多个任务同时拉起把电脑卡爆。

```
┌────────────┐   reslock run -p blender-render   ┌────────────────────┐
│ 任务 A      │ ─────────────────────────────────► │ 拿到租约，开跑      │
│ ForestHDRP │                                    │ cpu=100 gpu=1 ...  │
└────────────┘                                    └────────────────────┘
┌────────────┐   reslock run -p blender-render   ┌────────────────────┐
│ 任务 B      │ ─────────────────────────────────► │ WAITING ... 排队中  │
│ 末日镖局    │       FIFO 等待，A 结束立刻接手     │ (不抢 CPU)          │
└────────────┘                                    └────────────────────┘
```

## 解决什么问题

豆包工作等 Agent 平台里，每个任务/会话各干各的、记忆不相通，但**它们共用同一台电脑**。一个任务在跑 Blender 渲染时，另一个任务也起了一个 Blender 渲染（或者 Godot 录屏、Unity 构建、视频转码），CPU 线程、内存、GPU 瞬间打满，用户连正常办公都卡。

常见的“临时办法”都有坑：

- 让模型自己猜“现在系统忙不忙” → 多个任务同时观察到“还有余量”，然后同时启动，照样卡死；
- 用 `Get-Process blender | Stop-Process` 清场 → 会把别的任务正在跑的进程一起杀掉；
- 简单的 `lockfile` 互斥 → 任务崩溃后锁永远不释放；或者锁粒度太粗，轻量任务也被堵住。

reslock 的做法是**显式声明资源 + 共享文件账本 + 自动过期**：

- **显式租约**：开工前声明需要多少 CPU / GPU / 内存（或一个预设名），额度够才开工；
- **多资源池、全有或全无**：`cpu=100` 是整机份额，`gpu=1` 是 GPU 槽位，`ram=6144` 是 MB 预算，`blender` 这种未定义名字是独占锁；一个请求要么全部满足，要么一个都不占；
- **先来后到**：等待者登记 FIFO 票号，后来的非阻塞请求不能插队，避免饿死；
- **生命周期自动化**：`run` 包装模式由心跳线程续租，包装进程存活租约就有效；进程被杀后 3 秒内自动回收；手动租约按 TTL 过期；
- **跨会话、跨进程、零依赖**：单文件 Python 3.8+，状态放在用户目录，不依赖任何后台服务或第三方库。

## 特性

- `run` 包装执行：拿锁 → 跑原命令 → 心跳 → 自动释放，**原样返回子命令退出码**；拿不到资源/等待超时返回 `75`（`EX_TEMPFAIL`），超时被杀返回 `124`；
- `--wait` FIFO 排队，等待中定期刷新排队心跳，超时自动撤票；
- 手动 `acquire / renew / release` 用于跨多个命令的持续占用；
- 跨进程互斥用原子 `mkdir` 实现（不依赖 `flock` 在 Windows 上的缺失），互斥区只有毫秒级；
- 原子写文件（临时文件 + `os.replace`），读方永远看不到半截 JSON；
- 崩溃/强杀/断电自动回收，`doctor` 可诊断残留；
- `history.jsonl` 占用流水：谁在什么时候拿了什么、跑了多久、退出码多少、哪条租约过期被回收；
- 纯 ASCII 的 CLI 输出和明确的退出码，方便任何 Agent 解析；`status --json` 给程序用；
- `run --timeout N` 可给单条命令设上限，到点只杀**自己的**进程树（Windows 用 `taskkill /T`，POSIX 用进程组）；
- 自带 19 个端到端测试，GitHub Actions 三平台跑（Linux / Windows / macOS × Python 3.10 / 3.12 / 3.13）。

## 安装

要求 Python 3.8+，无第三方依赖。

### 作为 Agent Skill 安装

把整个目录复制到你的 skills 目录，或：

```powershell
# Windows
.\install.ps1 -SkillsDir "C:\path\to\skills"
```

```bash
# Linux / macOS
./install.sh /path/to/skills
```

复制后的结构为 `<skills>/agent-resource-lock/{SKILL.md,scripts/,references/,examples/}`。Agent 读到 `SKILL.md` 就会在跑重型命令前用 `reslock` 排队。

### 直接用命令行

```bash
python3 scripts/reslock.py status
```

也可以把 `scripts/reslock.sh` 或 `scripts/reslock.cmd` 加到 PATH。

## 快速开始

```bash
python3 scripts/reslock.py status                       # 看谁占着资源
python3 scripts/reslock.py run -p blender-render \
    --label "ForestHDRP-扩建渲染" --wait 1800 \
    -- blender -b scene.blend -a                        # 拿锁 → 渲染 → 自动释放
python3 scripts/reslock.py history --limit 10           # 看占用流水
```

`status` 输出示例：

```
reslock 1.0.0  host=DESKTOP-9D23LEN  state=C:\Users\Administrator\AppData\Local\AgentResourceLock
RESOURCES
  cpu    [##########]  100/100  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
  gpu    [##########]  1/1  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
  ram    [###.......]  4096/16384  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
LEASES (1 active)
  a1b2c3d4e5f6  run   pid=23456  age=3m12s  pid 23456 alive   needs=cpu=100,gpu=1,ram=4096  label='ForestHDRP-扩建渲染'
WAITERS (1)
  w9f8e7d6c5b  needs=cpu=100,gpu=1,ram=4096  pid=31120  label='末日镖局-特战录屏'
```

## 命令

| 命令 | 说明 |
|---|---|
| `status [--json]` | 资源占用、活动租约、排队者 |
| `run [需求] [--wait S] [--ttl S] [--timeout S] -- CMD...` | 拿锁执行并自动释放 |
| `acquire [需求] [--wait S] [--ttl S]` | 手动拿锁，输出 `RESLOCK_LEASE_ID=<id>` |
| `renew <id> [--ttl S]` | 续期手动锁 |
| `release <id>` | 释放租约 |
| `reap` | 清理过期租约和失效排队者 |
| `history [--limit N]` | 最近占用流水 |
| `config` | 显示配置路径与内容 |
| `doctor` | 环境与状态自检 |

需求写法（`run` / `acquire` 通用）：

```bash
-p blender-render                     # 预设
-r gpu -r cpu=50 -r ram=4096 -r blender   # 单项资源；未定义的名字 = 独占锁
--need cpu=100,gpu=1,ram=6144         # 显式列表，覆盖预设中的同名资源
--label "我的任务-渲染"
```

退出码：`0–125` 透传子命令；`75` 资源忙/等待超时；`124` `--timeout` 触发；`126/127` 无法启动/找不到命令；`130` Ctrl-C；`2` 参数错误。

## 配置

首次运行会自动生成 `config.json`：

- Windows：`%LOCALAPPDATA%\AgentResourceLock\config.json`
- Linux / macOS：`~/.local/state/agent-resource-lock/config.json`
- 覆盖：环境变量 `RESLOCK_HOME`（状态目录）或 `RESLOCK_CONFIG`（配置文件）

默认配置（`ram` 容量自动取物理内存 50%）：

```json
{
  "version": 1,
  "resources": {
    "cpu": {"capacity": 100, "unit": "%"},
    "gpu": {"capacity": 1, "unit": "slot"},
    "ram": {"capacity": 16384, "unit": "MB"}
  },
  "presets": {
    "heavy": {"cpu": 100, "ram": 8192},
    "medium": {"cpu": 50, "ram": 4096},
    "light": {"cpu": 25, "ram": 1024},
    "gpu": {"gpu": 1, "cpu": 50, "ram": 4096},
    "blender-render": {"cpu": 100, "gpu": 1, "ram": 6144},
    "blender-light": {"cpu": 50, "ram": 2048},
    "godot-render": {"cpu": 100, "gpu": 1, "ram": 4096},
    "unity-build": {"cpu": 100, "ram": 8192}
  }
}
```

按自己的机器改：核多线程多可以把 `cpu` 容量当“线程份额”用（比如 24 线程设 `capacity: 24`，重活申请 `cpu: 16`）；内存预算调大调小都可以；新增自己的预设（如 `blender-cpu-only`、`pr-render`）。也可以定义自己专属的资源名和容量做加权池。

## 目录结构

```
agent-resource-lock/
├─ SKILL.md                  # Agent 读取的 skill 说明（含硬性规则、流程、陷阱）
├─ README.md
├─ LICENSE                   # MIT
├─ install.ps1 / install.sh  # 复制到 skills 目录
├─ scripts/
│  ├─ reslock.py             # 核心 CLI（单文件、零依赖）
│  ├─ reslock.cmd            # Windows 便捷入口
│  └─ reslock.sh             # 类 Unix 便捷入口
├─ references/
│  ├─ PROTOCOL.md            # 设计：目录布局、租约/排队者 schema、存活判定、崩溃恢复
│  └─ TROUBLESHOOTING.md     # 常见报错与处置
├─ examples/
│  ├─ usage.md               # 多任务场景示例
│  └─ config.example.json
├─ tests/test_reslock.py     # 19 个端到端测试
└─ .github/workflows/test.yml
```

## 测试

```bash
python -m unittest discover -s tests -v
```

## 适用范围与边界

- **同一台电脑、同一个用户**：共享的是用户目录下的文件账本；不同 Windows 用户、不同机器不共享。
- **靠自愿遵守**：只有经过 `reslock run` / `acquire` 的进程才受约束；用户在图形界面里手动起的 Blender 它看不到。
- **不杀进程**：除了 `run --timeout` / Ctrl-C 清理自己启动的子进程树，reslock 从不发送终止信号；过期锁只是从账本里移除记录。
- **PID 复用**：`run` 租约靠包装进程 pid 存活判定，极端情况下 pid 被系统复用到无关进程会延迟回收，但心跳 TTL（默认 30 秒）和 `--ttl` 兜底。
- **网络盘 / 休眠**：休眠唤醒后心跳可能滞后；`run` 租约以本机 pid 存活为准，手动租约按 TTL 判断，给手动锁留足 TTL 即可。

## License

MIT © 2026 gyy147852qq-boop