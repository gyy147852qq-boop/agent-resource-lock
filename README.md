# Agent Resource Lock（reslock）

给多任务、多会话的 AI Agent 用的一把**跨进程资源排队锁**：Blender、Godot、Unity 等重型任务不再被多个任务同时拉起把电脑卡爆。

```
任务 A: reslock run -p blender-render -- ...   → 拿到租约，开跑
任务 B: reslock run -p blender-render -- ...   → WAITING 排队（FIFO），A 跑完自动接手
任务 C: reslock run -p light -- ...            → 额度够，和 A 并行跑
```

- 三个命令：`status`、`run`、`config`。租约跟 `run` 包装进程同生共死（pid 存活判定），没有心跳、TTL、手动锁；包装进程被强杀/断电，下次调用自动回收。
- 资源池：`cpu`(0–100%)、`gpu`(1 槽)、`ram`(MB，默认物理内存 50%)；配置里没定义的名字（`-r blender`）= 独占锁；排队 FIFO，非阻塞请求不能插队。
- 原子 `mkdir` 互斥，临时文件 + `os.replace` 写记录，读取遇瞬时 `PermissionError` 重试；单文件 Python 3.8+，零依赖。

## 用法

```powershell
$R = "<skill目录>\scripts\reslock.py"        # Windows 也可用 reslock.cmd
python -X utf8 $R status                      # 看谁占着资源（--json 机器可读）
python -X utf8 $R run -p blender-render --label "ForestHDRP-扩建渲染" --wait 1800 -- blender -b scene.blend -a
python -X utf8 $R config
```

需求：`-p 预设`（`,` 连写）、`-r 名字[=数量]`、`--need cpu=100,gpu=1,ram=6144`。
退出码：`0–125` 透传；`75` 资源忙/超时；`126/127` 无法启动/找不到；`130` Ctrl-C；`2` 参数错误。详细规则、预设与常见情况见 [SKILL.md](SKILL.md)。

## 配置

首次运行生成 `config.json`：Windows `%LOCALAPPDATA%\AgentResourceLock\config.json`，其他系统 `~/.local/state/agent-resource-lock/config.json`（`RESLOCK_HOME` / `RESLOCK_CONFIG` 可覆盖）。可改容量（如 24 线程把 `cpu` 设为 24）、加减预设、新增资源池（如 `"encoder": {"capacity": 1}`）。

## 安装、测试与结构

把 `SKILL.md`、`scripts/` 复制到 skills 目录下的 `agent-resource-lock/`（逐文件覆盖，不会嵌套）。`python -m unittest discover -s tests` 运行 14 个端到端测试；CI 在 Linux / Windows / macOS × Python 3.10 / 3.12 / 3.13 上跑。

`SKILL.md`（Agent 读取说明）· `scripts/reslock.py` · `scripts/reslock.cmd` · `tests/test_reslock.py` · `.github/workflows/test.yml` · `LICENSE`(MIT)

边界：账本按系统用户隔离；只管经过 `reslock run` 的命令；只结束自己启动的子进程树。