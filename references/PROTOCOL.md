# reslock 协议与设计

本文描述 `scripts/reslock.py` 的落盘布局、状态机与故障恢复规则，便于排查问题和二次开发。

## 状态目录

| 平台 | 默认路径 |
|---|---|
| Windows | `%LOCALAPPDATA%\AgentResourceLock\` |
| Linux / macOS | `${XDG_STATE_HOME:-~/.local/state}/agent-resource-lock/` |

环境变量：`RESLOCK_HOME` 覆盖状态目录，`RESLOCK_CONFIG` 覆盖配置文件路径（默认 `<state>/config.json`）。

```
<state>/
├─ config.json           # 资源容量与预设（首次运行自动生成）
├─ leases/<id>.json      # 每条活动租约一个文件（原子写入）
├─ queue/<wid>.json      # 每个 FIFO 等待者一个票号文件
├─ .mutex/               # 跨进程互斥目录（mkdir 原子创建），meta.json 记 {pid, host, created_at}
└─ history.jsonl         # 追加式流水：acquired / released / done / expired
```

所有 JSON 写入都是“同目录临时文件（`.name.pid.rand.tmp`）→ `os.replace`”，读方不会看到半截内容。临时文件名不以 `.json` 结尾，不会被扫描误读。

## 租约（lease）schema

```json
{
  "id": "a1b2c3d4e5f6",
  "label": "ForestHDRP-扩建渲染",
  "mode": "run",              // "run" 包装模式 | "lease" 手动模式
  "pid": 23456,               // run 模式 = 包装进程 pid；lease 模式仅作记录
  "host": "DESKTOP-XXX",      // 创建租约的主机名
  "needs": {"cpu": 100.0, "gpu": 1.0, "ram": 4096.0},
  "created_at": 1797000000.0, // unix 秒
  "heartbeat_at": 1797000120.0,
  "ttl": 30.0,                // 心跳有效期（秒）
  "cwd": "F:\\ForestHDRP",
  "cmd": "blender -b scene.blend -a",
  "version": "1.0.0"
}
```

等待者（waiter）schema：

```json
{
  "id": "w9f8e7d6c5b",
  "seq": 1797000000123456789, // time.time_ns()，FIFO 排序依据
  "pid": 31120,
  "host": "DESKTOP-XXX",
  "needs": {"cpu": 100.0, "gpu": 1.0, "ram": 4096.0},
  "label": "末日镖局-特战录屏",
  "created_at": 1797000000.0,
  "heartbeat_at": 1797000000.0,
  "ttl": 60.0
}
```

## 存活判定

对每条租约，令 `hb = heartbeat_at`，`ttl = ttl`，`t = now()`：

- **run 模式，且 host 是本机**：`pid_alive(pid)` 为真 → 有效（哪怕心跳旧了，进程还活着就说明它还没跑完）；pid 不存在 → 再给 `min(ttl, 3)` 秒宽限（默认 3 秒），之后视为死亡可回收。
- **手动 lease 模式，且 host 是本机**：`t < hb + ttl` 才有效。`renew` 把 `heartbeat_at` 刷新为当前时间，可同时改 `ttl`。
- **host 不是本机**：`t < hb + ttl`（退化为心跳判断）。

等待者：host 是本机且 pid 不存在 → 立即失效；否则 `t < hb + ttl`。等待中的进程每 5 秒刷新一次 `heartbeat_at`（TTL 60 秒）。

`pid_alive` 的实现：

- Windows：`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess == STILL_ACTIVE`；打不开且错误码为 5（拒绝访问）视为存活，避免误抢别人（其他用户）的租约。**不使用 `os.kill(pid, 0)`**，Windows 上它可能直接把进程杀掉。
- POSIX：`os.kill(pid, 0)`，`ProcessLookupError` 视为不存在，`PermissionError` 视为存在；另外额外排除 zombie（Linux 读 `/proc/<pid>/stat` 状态字段为 `Z`/`X`，macOS 用 `ps -o stat=`），因为被 SIGKILL 但父进程尚未回收的僵尸进程仍然会响应 `kill(pid, 0)`，不排除的话它会一直占着 run 租约。

## 原子性与互斥

所有改变账本的操作（获取、释放、续期、回收）都在 `FileMutex` 临界区内完成：

1. `os.mkdir(<state>/.mutex)` —— 本地文件系统上“目录不存在则创建”是原子的，只有一个进程成功；
2. 成功后写入 `meta.json`（pid / host / created_at），执行毫秒级的“读账本 → 判容量 → 写租约/删租约 → 追加流水”；
3. 退出时删 `meta.json` 再 `rmdir`；
4. 竞争失败者每 20–50 ms 重试，默认 15 秒超时（`MutexTimeout`）。

互斥目录的陈旧判定（防止持有者在临界区里被强杀）：

- 有 `meta.json` 且 host 同机、pid 已死 → 陈旧，后来者可 `rmtree` 后重试；
- 有 `meta.json` 但 `now - created_at > 30s` → 陈旧（临界区正常只有几毫秒，不可能跑 30 秒）；
- `meta.json` 不存在且目录 mtime 超过 5 秒 → 陈旧（创建目录后还没来得及写 meta 就被杀）。

## 获取算法（`try_acquire`）

在互斥区内按顺序执行：

1. **回收**：删除所有失效租约与失效等待者（写入 `expired` 流水）。
2. **FIFO 让路**：取出所有有效等待者按 `seq` 升序排列；对每个 `seq` 小于自己的等待者，如果它与本次请求有任意同名资源重叠（非零交集），直接判定忙碌：
   `queued behind waiter <id> (<label>, needs=<...>)`。
   非阻塞调用者（没有登记票号）同样会被任何更早的冲突等待者挡住，从而不能插队。
3. **容量检查（全有或全无）**：对请求中的每个资源：
   - 配置里有该资源：`used = sum(活跃租约中该资源的 amount)`，要求 `used + amount <= capacity`；
   - 配置里没有（隐式资源）：要求没有任何活跃租约占用它（独占语义，容量视为 1）。
   任何一项不满足就返回原因字符串（包含资源使用量、剩余量、占用租约 id/标签），**不写任何东西**。
4. **落盘**：生成 12 位十六进制 id，写 `leases/<id>.json`，删除自己的等待票号文件（如果有），追加 `acquired` 流水，返回租约。

因为“检查 + 占用”在同一互斥区里完成，不存在两个进程同时看到“还剩 1 个槽位”然后都拿到的竞态。

## 等待与排队

`acquire_with_wait`：

- `wait <= 0`：只尝试一次，失败即返回忙碌（退出码 75）；
- `wait > 0`：先登记票号文件（`seq = time.time_ns()`），然后循环：
  - 尝试获取；成功 → 返回（票号文件已在获取时删除）；
  - 超过 deadline → 返回超时（`RESOURCE_BUSY ... reason=timed out after Ns; last blocker: ...`）；
  - 每 5 秒刷新票号心跳；每 0.35–0.65 秒重试一次（带抖动，错开多个等待者）；
  - 无论成功、超时、异常，`finally` 里都会删除自己的票号文件，不会留下幽灵等待者。

`run` 的等待行为与 `acquire` 完全一致，拿到租约后才启动子命令。

## `run` 的生命周期

1. 用当前包装进程的 pid 申请 `mode=run` 的租约（默认 `ttl=30`，心跳间隔 `ttl/3`）；
2. 启动守护线程 `LeaseHeartbeat`：每隔 `ttl/3` 秒读取 `leases/<id>.json`、更新 `heartbeat_at`、原子写回；租约文件消失（被外部释放）则线程退出；
3. `subprocess.Popen(cmd)` 继承当前 stdio（stdout/stderr 不被 reslock 接管，管道语义不变）。POSIX 下子进程放入独立进程组（`start_new_session=True`），便于整组回收；
4. 等待子进程：
   - 正常退出：`rc = 子进程退出码`；
   - `--timeout` 到点：`kill_tree`（Windows `taskkill /PID <pid> /T /F`，POSIX 先 `SIGTERM` 进程组再 `SIGKILL`），`rc = 124`；
   - Ctrl-C：同样 `kill_tree`，`rc = 130`；
   - 命令不存在 / 无法启动：`rc = 127 / 126`；
5. `finally`：停心跳线程（join ≤ 2 秒）→ `release_lease(id, "done", {exit, duration_s, cmd, timeout, interrupted?})` 删除租约文件并写流水 → 向 stderr 打印 `RESLOCK released ...`；
6. 返回 `rc`（POSIX 信号导致的负退出码转换成 `128 + signum`）。

包装进程被强杀时：心跳线程随之消失，`pid_alive(pid)` 变假，租约在 3 秒宽限后被任意下一次 `try_acquire` / `reap` 自动回收。

## 资源模型细节

- `cpu`、`ram`、`gpu` 只是默认配置里的三个资源名，没有特殊硬编码；你可以增加任意资源名及容量（例如 `disk_io: 4`、`encoder: 1`），用 `-r disk_io=2` 申请。
- 隐式资源（配置里没有的名字，如 `-r blender`）：容量视为 1 的独占锁；请求 `blender=2` 也只会与任何其他占用者互斥。
- 请求量超过配置容量会在参数解析阶段直接报错（退出码 2），不会进入排队死等。
- 预设（`presets`）就是“若干 `资源名 -> 数量` 的命名集合”；多个 `-p` 依次覆盖同名资源；`-r/--need` 再覆盖预设中的同名资源。

## 崩溃恢复与自愈

| 场景 | 结果 |
|---|---|
| `run` 包装进程正常结束 / 异常退出 / 子命令非零退出 | `finally` 释放租约 |
| 包装进程被 `kill -9` / `taskkill /F` / 机器重启 | 下次任何账本操作发现 pid 不存在，3 秒宽限后回收 |
| 手动租约忘记释放 | `heartbeat_at + ttl` 到期后自动回收 |
| 进程在互斥区内被杀 | 陈旧互斥目录被后来者清理（pid 死 / 超过 30 秒） |
| 写 JSON 一半时断电 | 临时文件残留（`doctor` 会统计 `.tmp`），正式文件保持旧版本或不存在，不影响读取 |
| 等待者进程被杀 | 票号 pid 不存在或 60 秒心跳到期，被自动清理，不会堵住后来者 |
| 收件箱损坏（非法 JSON） | 读取时跳过该文件；`doctor` 可提示；`reap` 清理失效项 |

## 已知边界

- 账本按用户目录隔离：同一台电脑的不同系统用户之间不共享。
- 需要本地文件系统；放在网络共享盘上时 `mkdir` 原子性取决于服务端，不保证正确。
- pid 复用（旧租约的 pid 被系统分配给新进程）会导致 run 租约被误判存活，最长持续到该无关进程退出；默认 TTL 30 秒的心跳只用于跨主机兜底，不纠正本机 pid 存活判定。
- 只约束遵守协议的进程；不受约束的 GUI 手工操作不在账本里。