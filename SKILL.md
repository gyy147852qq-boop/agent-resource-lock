---
name: agent-resource-lock
description: 多任务共享一台电脑时的资源排队锁（reslock）。当你要运行长时间吃满 CPU、GPU、内存的重型命令（Blender 渲染、Godot 录屏/导出、Unity 构建、编译、视频转码、模型训练等），或用户提到多个任务抢 Blender、电脑卡顿、资源冲突、排队、reslock 时使用：先用 reslock 取号，额度不够自动排队，跑完自动释放，避免多个豆包任务同时挤兑把电脑卡爆。
---

# Agent Resource Lock（reslock）

多任务/会话共用一台电脑时的跨会话文件锁：重活开工前声明资源，额度够就跑，不够就排队或返回 75，跑完自动释放；包装进程被强杀/断电后，下次调用自动按 pid 回收名额。它从不杀进程、不碰别人的锁。

## 规则

1. **重活一律用 `run` 包装**：`python -X utf8 <本 skill>/scripts/reslock.py run -p <预设> --label "<工程-操作>" --wait 1800 -- <原命令>`；不得绕过锁直接起 Blender 渲染 / Godot 录屏 / Unity 构建等满负载进程。
2. **先看忙不忙**：`status`（或 `status --json`）。
3. **返回 75 就排队或让路**：带 `--wait` 重试；等不到先做不占资源的准备工作，稍后再来，或改用更小的档位。
4. **不杀别人的进程、不删别人的锁**；不降级抢跑（别把 `cpu=100` 偷改成 `cpu=10`）；`--label` 写清身份，多步骤长流程包成一条命令交给 `run`；本机 GodotGuard 等隐藏包装纪律照常遵守。

## 命令

`python -X utf8 <本 skill>/scripts/reslock.py <status|run|config> ...`（Windows 也可 `reslock.cmd`）

| 命令 | 作用 |
|---|---|
| `status [--json]` | 资源占用、活动租约（id/pid/时长/需求/标签）、排队者 |
| `run [需求] [--wait 秒] [--label "..."] -- 命令...` | 拿锁 → 执行 → 自动释放，原样返回命令退出码 |
| `config` | 打印配置路径和内容（可改容量/预设） |

需求：`-p 预设`（`,` 连写）；`-r 名字[=数量]`（配置里没有的名字 = 独占锁，如 `-r blender`）；`--need cpu=100,gpu=1,ram=6144`（覆盖预设同名项）。

资源池 `cpu`(0–100%)、`gpu`(1 槽)、`ram`(MB，默认物理内存 50%，本机约 15360)。
预设：`blender-render`(cpu100,gpu1,ram6144) · `blender-light`(cpu50,ram2048) · `godot-render`(cpu100,gpu1,ram4096) · `unity-build`(cpu100,ram8192) · `heavy`(cpu100,ram8192) · `medium`(cpu50,ram4096) · `light`(cpu25,ram1024) · `gpu`(gpu1,cpu50,ram4096)。不确定用 `medium`，明显吃满全机用 `heavy`，只想同一软件别同时开两份用 `-r blender` / `-r unity`。

退出码：`0–125` 命令原样透传；`75` 没拿到资源/等待超时；`126/127` 无法启动/找不到；`130` Ctrl-C（撤票并清理自己启动的进程树）；`2` 参数错误。

## 示例

```powershell
$R = "<本 skill 目录>\scripts\reslock.py"
python -X utf8 $R status
python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- blender -b scene.blend -a
```

被占用时打印 `WAITING resource busy: ...`（附持有者），前一个跑完自动轮到；等待中 `status` 的 `WAITERS` 能看到自己。租约一直占着就 `status` 看 pid，包装进程被强杀/断电的租约下次自动清理，不要杀别的进程或删账本。

账本：Windows `%LOCALAPPDATA%\AgentResourceLock\`（同机同用户共享），其他系统 `~/.local/state/agent-resource-lock/`，`RESLOCK_HOME` 可覆盖。只管经过 `run` 的命令，用户手动点的渲染看不到。