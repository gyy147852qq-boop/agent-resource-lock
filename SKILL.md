---
name: agent-resource-lock
description: 多任务共享一台电脑时的资源排队锁（reslock）。当你要运行长时间吃满 CPU、GPU、内存的重型命令（Blender 渲染、Godot 录屏/导出、Unity 构建、编译、视频转码、模型训练等），或用户提到多个任务抢 Blender、电脑卡顿、资源冲突、排队、reslock 时使用：先用 reslock 取号，额度不够自动排队，跑完自动释放，避免多个豆包任务同时挤兑把电脑卡爆。
---

# Agent Resource Lock（reslock）

豆包工作的多个任务/会话共用同一台电脑的 CPU、GPU、内存。reslock 是一把跨会话文件锁：重活开工前先声明需要的资源，额度够就立刻跑，不够就排队或返回 75，跑完自动释放；任务被强杀/断电，下一次调用会自动回收它的名额。它从不杀进程、不碰别人的锁。

## 规则

1. **重活一律用 `run` 包装**：`python -X utf8 <本 skill>/scripts/reslock.py run -p <预设> --label "<工程-操作>" --wait 1800 -- <原命令>`。不许绕过锁直接起 Blender 渲染 / Godot 录屏 / Unity 构建等满负载进程。
2. **先看忙不忙**：`status`（或 `status --json`）。
3. **返回 75 就排队或让路**：带 `--wait` 重试；等不到就先做不占资源的准备工作（读代码、改脚本、写文档），稍后再来。
4. **不杀别人的进程、不删别人的锁**；不降级抢跑（别把 `cpu=100` 偷改成 `cpu=10`）。
5. **标签写清身份**：`--label "ForestHDRP-扩建渲染"`，方便 `status` 看清谁占着。
6. 多步骤长流程包成一条命令交给 `run`（如 `run -p heavy --wait 1800 -- powershell -File task.ps1`）。工具自带的隐藏包装纪律（如本机 GodotGuard）照常遵守。

## 命令

`python -X utf8 <本 skill>/scripts/reslock.py <status|run|config> ...`（Windows 也可 `reslock.cmd`）

| 命令 | 作用 |
|---|---|
| `status [--json]` | 资源占用条、活动租约（id/pid/占用时长/需求/标签）、排队者 |
| `run [需求] [--wait 秒] [--label "..."] -- 命令...` | 拿锁 → 执行原命令 → 自动释放；原样返回命令退出码 |
| `config` | 打印配置路径和内容（可改容量/预设） |

需求写法：`-p 预设`（`,` 可连写）；`-r 名字[=数量]`（配置里没有的名字 = 独占锁，如 `-r blender`）；`--need cpu=100,gpu=1,ram=6144`（覆盖预设同名项）。

退出码：`0–125` 原样透传命令；`75` 没拿到资源/等待超时；`126/127` 命令无法启动/找不到；`130` Ctrl-C；`2` 参数错误。

资源池：`cpu`（整机 0–100%）、`gpu`（1 槽）、`ram`（MB，默认物理内存 50%，本机约 15360）。

| 预设 | 需求 | 用于 |
|---|---|---|
| `blender-render` | cpu=100, gpu=1, ram=6144 | Blender 渲染 / Cycles / 动画 / 重 bake |
| `blender-light` | cpu=50, ram=2048 | Blender 轻脚本、预览单帧 |
| `godot-render` | cpu=100, gpu=1, ram=4096 | Godot `--write-movie` 录屏、批量截图 |
| `unity-build` | cpu=100, ram=8192 | Unity `-batchmode` 构建 |
| `heavy` | cpu=100, ram=8192 | 全量编译、转码、训练等满负载 |
| `medium` | cpu=50, ram=4096 | 中等构建、增量编译 |
| `light` | cpu=25, ram=1024 | 小测试、轻脚本 |
| `gpu` | gpu=1, cpu=50, ram=4096 | 吃 GPU 但不吃满 CPU |

不确定用 `medium`；明显吃满全机用 `heavy`；只想“同一软件别同时开两份”用 `-r blender` / `-r unity`。

## 示例

```powershell
$R = "<本 skill 目录>\scripts\reslock.py"
python -X utf8 $R status
python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- blender -b scene.blend -a
```

另一个任务同时在跑 `blender-render` 时，它会打印 `WAITING resource busy: cpu needs 100 but only 0/100 free (holders: ...)`，前一个跑完自动轮到它；等待超时返回 75 并说明是谁占着。

## 常见情况

- **等待中**：`status` 的 `WAITERS` 能看到自己；Ctrl-C 可撤票，不会留残留。
- **等不到（75）**：先做别的准备，稍后带更长 `--wait` 再来，或改用更小档位（`blender-light` / `medium`）。
- **租约一直占着**：`status` 里看 pid；包装进程被强杀/断电的租约，下次 `status` 或 `run` 时自动清理，不用手动处理。不要为此杀别的进程或删 `%LOCALAPPDATA%\AgentResourceLock\`。
- **账本位置**：Windows `%LOCALAPPDATA%\AgentResourceLock\`（同机同用户所有任务共享），其他系统 `~/.local/state/agent-resource-lock/`；`RESLOCK_HOME` 可覆盖。
- **锁不是沙箱**：只管经过 `run` 的命令；用户手动在图形界面点的渲染它看不到。