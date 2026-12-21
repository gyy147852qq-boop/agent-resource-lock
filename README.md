# Agent Resource Lock（reslock v2）

> 给多任务、多会话的 AI Agent 用的一把**跨进程资源排队锁**：Blender、Godot、Unity 这些重型任务不再被多个任务同时拉起把电脑卡爆。

```
任务 A: reslock run -p blender-render -- ...   → 拿到租约，开跑
任务 B: reslock run -p blender-render -- ...   → WAITING 排队（FIFO），A 跑完自动接手
任务 C: reslock run -p light -- ...            → 额度够，和 A 并行跑
```

## 理念（v2 简化版）

只有三件事：**声明需求 → 拿号（或排队）→ 跑完自动释放**。

- 租约跟 `reslock run` 包装进程同生共死：进程结束自动释放，进程被强杀/断电后，下一次 `status`/`run` 自动按 pid 回收；没有心跳、没有 TTL、没有手动锁。
- 需求就是几个带容量的资源池：`cpu`（0–100%）、`gpu`（1 槽）、`ram`（MB，默认物理内存 50%）；配置里没定义的名字（如 `-r blender`）= 独占锁。
- 排队先来后到（FIFO）：后来的非阻塞请求不能插队，避免饿死。
- 跨进程互斥用原子 `mkdir`，写文件用临时文件 + `os.replace`；读取记录遇到短暂的 `PermissionError`（Windows 上另一进程正在替换该文件时会出现）会重试而不是跳过，避免活着的租约被瞬时看不见。零第三方依赖，单文件 Python 3.8+。

命令：`status`、`run`、`config` 三个。相比 v1 去掉了 `acquire/renew/release/reap/history/doctor`、手动租约、心跳线程、TTL、`--ttl`、`--timeout`，脚本从约 1260 行减到约 750 行，文档从 6 份减到 2 份。旧版 `run`/`status` 用法和预设名完全兼容。

## 用法

```powershell
$R = "<skill目录>\scripts\reslock.py"        # Windows 也可用 reslock.cmd
python -X utf8 $R status                      # 看谁占着资源
python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- blender -b scene.blend -a
python -X utf8 $R config                      # 查看/修改配置路径
```

bash：`python3 scripts/reslock.py ...`

`status` 输出示例：

```
reslock 2.0.1  state=C:\Users\Administrator\AppData\Local\AgentResourceLock
RESOURCES
  cpu   [##########]  100/100  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
  gpu   [##########]  1/1  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
  ram   [###.......]  6144/15360  <- a1b2c3d4e5f6(ForestHDRP-扩建渲染)
LEASES (1 active)
  a1b2c3d4e5f6  pid=23456  age=3m12s  needs=cpu=100,gpu=1,ram=6144  label='ForestHDRP-扩建渲染'
WAITERS (1)
  w9f8e7d6c5  pid=31120  needs=cpu=100,gpu=1,ram=6144  label='末日镖局-特战录屏'
```

### `run` 的选项

| 选项 | 说明 |
|---|---|
| `-p, --preset NAME` | 预设（逗号可连写），默认提供 `blender-render`、`blender-light`、`godot-render`、`unity-build`、`heavy`、`medium`、`light`、`gpu` |
| `-r, --resource NAME[=N]` | 单项资源，可重复；未在配置里定义的名字是独占锁（如 `-r blender`） |
| `--need cpu=100,gpu=1,ram=6144` | 显式需求，覆盖预设同名资源 |
| `--wait SEC` | 排队等待秒数；不写则资源忙时立即返回 75 |
| `--label TEXT` | 在 `status`/占用原因里显示的任务名（默认 `<目录名>:<命令名>`） |

退出码：子命令原样透传 `0–125`；`75` 资源忙/等待超时；`126/127` 无法启动/找不到命令；`130` Ctrl-C（会清理自己启动的进程树）；`2` 参数错误。

## 配置

首次运行自动生成 `config.json`：Windows 在 `%LOCALAPPDATA%\AgentResourceLock\config.json`，其他系统在 `~/.local/state/agent-resource-lock/config.json`（环境变量 `RESLOCK_HOME` / `RESLOCK_CONFIG` 可覆盖）。`python3 scripts/reslock.py config` 可直接查看。

```json
{
  "version": 2,
  "resources": {
    "cpu": {"capacity": 100, "unit": "%"},
    "gpu": {"capacity": 1, "unit": "slot"},
    "ram": {"capacity": 15360, "unit": "MB"}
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

可以按机器改容量（例如把 `cpu` 当“线程份额”，24 线程设 `capacity: 24`）、加减预设、新增自定义资源池（如 `"encoder": {"capacity": 1}`，用 `-r encoder` 申请）。

## 安装

要求 Python 3.8+，无第三方依赖。把仓库里的 `SKILL.md`、`scripts/` 复制到你的 skills 目录下的 `agent-resource-lock/` 即可（重复覆盖安装直接逐文件覆盖，不会嵌套目录）：

```powershell
New-Item -ItemType Directory -Force "<skills>\agent-resource-lock\scripts" | Out-Null
Copy-Item SKILL.md "<skills>\agent-resource-lock\" -Force
Copy-Item scripts\reslock.py, scripts\reslock.cmd "<skills>\agent-resource-lock\scripts\" -Force
```

## 测试

```bash
python -m unittest discover -s tests -v
```

14 个端到端测试覆盖：退出码透传、容量占用与释放、加权 CPU 池、全有或全无、隐式独占锁、FIFO 排队、等待超时、包装进程被强杀（含 POSIX 僵尸进程）自动回收、自动清理过期记录、读取瞬时错误重试、参数校验等。GitHub Actions 在 Linux / Windows / macOS × Python 3.10 / 3.12 / 3.13 上运行。

## 仓库结构

```
agent-resource-lock/
├─ SKILL.md                 # Agent 读取的技能说明（规则、命令、预设）
├─ README.md
├─ LICENSE                  # MIT
├─ scripts/reslock.py       # 核心 CLI（单文件零依赖）
├─ scripts/reslock.cmd      # Windows 便捷入口
├─ tests/test_reslock.py
└─ .github/workflows/test.yml
```

## 边界

- 账本按用户目录隔离：同一台电脑、同一系统用户下的任务共享；不同用户/不同机器不共享。
- 只管经过 `reslock run` 的命令；GUI 手动操作看不到。
- 只结束自己启动的子进程树（Ctrl-C 时），从不发信号给其他进程。

## License

MIT © 2026 gyy147852qq-boop