# 多任务场景示例

以下用 PowerShell 写法展示；`$R` 指本 skill 的 `scripts\reslock.py`（bash 用 `python3 "$R"` 即可）。

```powershell
$R = "C:\Users\Administrator\AppData\Local\Doubao\User Data\Profile 2\.doubao\agent_mode\workspace\.user_skills\agent-resource-lock\scripts\reslock.py"
```

---

## 场景 1：两个任务同时要用 Blender 渲染

任务 A 正在渲染 ForestHDRP 的扩建地形，任务 B（另一个会话）也要用 Blender 渲染《末日镖局》的镜头。

**任务 A**（先到）：

```powershell
python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- blender -b "F:\ForestHDRP\scene.blend" -a
# stderr: RESLOCK acquired lease=4f1c9a2b7d10 label='ForestHDRP-扩建渲染' needs=cpu=100,gpu=1,ram=6144
# stdout: (blender 自己的输出)
# stderr: RESLOCK released lease=4f1c9a2b7d10 exit=0 duration=12m40s
```

**任务 B**（后到，自动排队）：

```powershell
python -X utf8 $R run -p blender-render --label "末日镖局-特战渲染" --wait 3600 -- blender -b "D:\MoRiBiaoJu\shots.blend" -a
# stderr: WAITING resource busy: cpu needs 100 but only 0/100 free (holders: 4f1c9a2b7d10(ForestHDRP-扩建渲染))
# ……等待期间不占任何 CPU/GPU，是 reslock 的轻量轮询（约每 0.5 秒一次读文件）
# A 结束后 B 自动拿到租约开跑：
# stderr: RESLOCK acquired lease=8b2e4c6a1f90 label='末日镖局-特战渲染' needs=cpu=100,gpu=1,ram=6144
```

**任务 C**（第三个会话只想确认一下现在忙不忙）：

```powershell
python -X utf8 $R status
```

```
reslock 1.0.0  host=DESKTOP-9D23LEN  state=C:\Users\Administrator\AppData\Local\AgentResourceLock
RESOURCES
  cpu    [##########]  100/100  <- 4f1c9a2b7d10(ForestHDRP-扩建渲染)
  gpu    [##########]  1/1  <- 4f1c9a2b7d10(ForestHDRP-扩建渲染)
  ram    [###.......]  6144/16384  <- 4f1c9a2b7d10(ForestHDRP-扩建渲染)
LEASES (1 active)
  4f1c9a2b7d10  run   pid=23456  age=3m12s  pid 23456 alive   needs=cpu=100,gpu=1,ram=6144  label='ForestHDRP-扩建渲染'
WAITERS (1)
  w9f8e7d6c5b  needs=cpu=100,gpu=1,ram=6144  pid=31120  label='末日镖局-特战渲染'
```

---

## 场景 2：重渲染 + 轻量预览可以并行

任务 A 占着 `blender-render`（cpu=100）时，任务 C 只需要导出一个模型、看一眼材质（`blender-light` 要 cpu=50, ram=2048）：**不满足，会排队**。
如果任务 A 改申请的是 `medium`（cpu=50, ram=4096），任务 C 的 `blender-light`（cpu=50, ram=2048）就能立刻并行拿到。

```powershell
# 任务 A 用一半资源
python -X utf8 $R run -p medium --label "末日镖局-中等精度预览" --wait 1800 -- blender -b shot.blend -a

# 任务 C 轻量任务（同一时间执行，不会等）
python -X utf8 $R run -p blender-light --label "末日镖局-导模型" --wait 600 -- blender -b -P export_fbx.py
```

---

## 场景 3：同一软件只允许开一份（独占锁）

不需要关心 CPU/RAM 具体数值，只想保证两个任务不会同时开 Blender / Unity：

```powershell
python -X utf8 $R run -r blender --label "Blender-导材质" --wait 600 -- blender --background --python edit.py
python -X utf8 $R run -r unity   --label "Unity-构建"   --wait 3600 -- "C:\Program Files\Unity\Hub\Editor\6000.0.30f1\Editor\Unity.exe" -batchmode -quit -projectPath "F:\ForestHDRP"
```

（`blender`、`unity` 没有在 `config.json` 里定义，自动按“容量 1 的独占资源”处理。）

---

## 场景 4：跨多个命令持续占用（手动租约）

任务需要在多个独立的 shell 调用里持续占用（例如一边逐帧渲染、一边人工检查中间结果）：

```powershell
# 1) 拿锁
python -X utf8 $R acquire -p blender-render --label "ForestHDRP-手工分帧渲染" --ttl 600
# ACQUIRED lease=3f2a9c1b04de label='ForestHDRP-手工分帧渲染' needs=cpu=100,gpu=1,ram=6144 ttl=600s
# RESLOCK_LEASE_ID=3f2a9c1b04de

# 2) 每做完一段就续期（注意在 TTL 到期前调用）
python -X utf8 $R renew 3f2a9c1b04de --ttl 600

# 3) 全部完成后释放；忘了释放的话，TTL 到期后自动回收
python -X utf8 $R release 3f2a9c1b04de
```

> 优先用 `run`：手动租约不会感知任务是否还活着，忘了释放会挡别人最多一个 TTL。

---

## 场景 5：等不到资源时怎么办（退出码 75）

```powershell
python -X utf8 $R run -p blender-render --label "临时预览" --wait 60 -- blender -b quick.blend -f 1
# RESOURCE_BUSY needs=cpu=100,gpu=1,ram=6144 reason=timed out after 60s; last blocker: cpu needs 100 but only 0/100 free (holders: ...)
# 退出码 75
```

处理方式（Agent 流程）：

1. 不要裸跑 Blender；先做不占资源的步骤：改脚本、读日志、写文档、跑静态检查；
2. 过一会儿再带更长的 `--wait` 重试，或改用更小的档位（`blender-light`）；
3. 向用户说明“Blender 资源被 <label> 占用，预计等待 / 已排队”。

---

## 场景 6：给命令加超时，防止一个任务无限占着

```powershell
python -X utf8 $R run -p godot-render --label "ForestHDRP-引擎截图" --timeout 2400 --wait 1800 -- `
  godot --path "F:\ForestHDRP" --write-movie shots.avi
# 到 2400 秒仍未结束：reslock 结束这段命令自己的进程树，返回退出码 124，并释放租约
```

---

## 场景 7：任务中途被杀 / 断电

```powershell
# 某任务的 run 包装进程被强杀（或机器重启）
python -X utf8 $R status
# LEASES (0 active, 1 stale; run `reslock reap`)
python -X utf8 $R reap
# REAPED leases=1 waiters=0
#   expired lease=4f1c9a2b7d10 label='ForestHDRP-扩建渲染' needs=cpu=100,gpu=1,ram=6144
```

`run` 租约在包装进程消失后最多 3 秒就会被任意下一次获取/`reap` 回收，不需要人工干预。

---

## 场景 8：按自己的机器改容量

24 线程的机器想把 CPU 当“线程份额”用，或内存预算想多留一点：

```powershell
python -X utf8 $R config     # 打印 config.json 的路径与内容
notepad "$env:LOCALAPPDATA\AgentResourceLock\config.json"
```

```json
{
  "version": 1,
  "resources": {
    "cpu": {"capacity": 24, "unit": "threads"},
    "gpu": {"capacity": 1, "unit": "slot"},
    "ram": {"capacity": 16384, "unit": "MB"},
    "ram_disk": {"capacity": 4, "unit": "slot"}
  },
  "presets": {
    "blender-render": {"cpu": 20, "gpu": 1, "ram": 6144, "ram_disk": 2},
    "blender-light": {"cpu": 6, "ram": 2048},
    "godot-render": {"cpu": 16, "gpu": 1, "ram": 4096},
    "unity-build": {"cpu": 20, "ram": 8192},
    "heavy": {"cpu": 24, "ram": 8192},
    "medium": {"cpu": 12, "ram": 4096},
    "light": {"cpu": 4, "ram": 1024}
  }
}
```