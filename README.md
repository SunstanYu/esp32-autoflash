# esp32-autoflash

Claude Agent SDK 驱动的 ESP32 固件自动化调试闭环：编译 → 烧录 → 限时抓串口日志 → 分析 → 判定。通过则结束；不通过且可自动修复则改代码重编；烧录失败/硬件存疑/迭代超限则咨询用户。

设计运行在插了 ESP32-S3 开发板的本机（Windows），agent 与硬件同机，无需远程代理。

## 路线图

- [x] 阶段 1：`config.py` + `read_serial.py` + `board_utils.py` — 不带 agent，跑通「检测 COM → 编译 → 烧录 → 限时读日志」四件事
- [x] **阶段 2**（本次）：`hooks.py` + `test_spec.md` + `system_prompt.md` — 判定规则与安全护栏
- [ ] 阶段 3：`agent.py` 串起闭环，端到端跑通
- [ ] 阶段 4：用真实 sketch 调 PASS 条件，压测迭代收敛

## 阶段 1：范围与用法

`phase1_verify.py` 依次跑：

1. 检测 COM 口（`arduino-cli board list`，检测不到则报错退出）
2. 编译 `sketch/`（`arduino-cli compile`）
3. 烧录（`arduino-cli upload`）
4. 限时读串口 `config.SERIAL_READ_DURATION` 秒（默认 10s，115200 波特率）

每一步都打印 OK/FAIL，任一步失败立即退出（非 0 exit code），不做自动重试或修复 —— 那是阶段 2/3 的事。

### 硬件交互点（重要）

这块 ESP32-S3 板子烧录和运行之间不会自动切换，需要手动按键：

- **烧录前**：按住 BOOT/IO0 进入下载模式
- **烧录后、读串口前**：按一下 RESET/EN 回到运行模式，否则串口读不到输出

`phase1_verify.py` 在这两个点会用 [interaction.py](interaction.py) 的 `confirm_mode_switch()` 阻塞在 `input()`，打印提示后等你按键完成再回车确认，才会继续下一步。阶段 3 引入 agent 后，这两个点要换成 `AskUserQuestion`（同样的位置，同样等用户确认后才能继续）——不能让 agent 在没人确认切换完成的情况下直接接着跑。

### 前置条件

- Windows（或任何装了 arduino-cli 的机器）+ ESP32-S3 开发板通过 USB 连接
- Python 3.10+
- [arduino-cli](https://arduino.github.io/arduino-cli/) 已安装并在 PATH 上，装好 esp32 核心：
  ```
  arduino-cli core install esp32:esp32
  ```
- `pip install -r requirements.txt`

### 运行

```
python phase1_verify.py
```

板子检测不到会自动报错；如需跳过自动检测，直接在 [config.py](config.py) 里把 `COM_PORT` 设成具体端口（如 `"COM5"`）。

### 文件说明

| 文件 | 作用 |
|---|---|
| [config.py](config.py) | 所有可调参数（FQBN、波特率、串口读取时长、迭代上限等） |
| [board_utils.py](board_utils.py) | `arduino-cli` 的薄封装：检测板子 / 编译 / 烧录 |
| [read_serial.py](read_serial.py) | 限时读串口，可独立作为 CLI 使用（`python read_serial.py --port COM5`） |
| [phase1_verify.py](phase1_verify.py) | 阶段 1 的四步验证入口 |
| [interaction.py](interaction.py) | 烧录/运行模式切换的人工确认点（阶段 3 会换成 `AskUserQuestion`） |
| [sketch/sketch.ino](sketch/sketch.ino) | 阶段 1 用的最小测试 sketch（启动打印 `BOOT_OK`，之后每秒打印 `alive`） |

## 阶段 2：范围与设计

`hooks.py` 实现的是**能不能跑**的护栏，`test_spec.md` 是**跑完了算不算过**的判定规则；两者分开，agent 判断对错用 test_spec.md，但无法绕过 hooks.py 的硬限制。阶段 3 接入 `ClaudeAgentOptions(hooks=hooks.build_hook_matchers())` 后即可生效，无需改动本文件。

### hooks.py 的四道护栏

| 护栏 | 机制 |
|---|---|
| 迭代硬上限 | `.iteration_count` 计数，达到 `config.MAX_ITERATIONS`（5）拦截 upload |
| Bash 命令白名单 | 只放行 `arduino-cli` / `python read_serial.py` / `python mode_confirm.py` / 基本文件查看命令 |
| 判定文件只读 | 拦截 Edit/Write 修改 `test_spec.md` / `agent.py` / `hooks.py` / `config.py` |
| 烧录/运行模式人工确认 | upload 前必须存在 `.mode_flash_confirmed`，read_serial 前必须存在 `.mode_run_confirmed`；两个标记都是一次性的（用完即删），意味着**每一轮**烧录、每一轮读串口都必须重新经过 AskUserQuestion 确认，不能只在第一轮问一次 |
| 串口互斥 | `.serial_lock`：PreToolUse 里对 upload/read_serial 加锁，PostToolUse 里释放，防止并发占用同一 COM 口 |

标记文件由 [mode_confirm.py](mode_confirm.py) 写入 —— agent 问完 `AskUserQuestion` 拿到用户"已切换完成"的答复后，运行 `python mode_confirm.py flash`（或 `run`）来打开对应的门。system_prompt.md 里写明了这个顺序。

已用一个 mock 版 `claude_agent_sdk`（本地未装真实包）跑过 `hooks.py` 全部 15 个分支的离线单测：白名单拦截、模式标记门禁与消耗、迭代计数递增与封顶、串口锁的加锁/并发拦截/释放、保护文件拦截，均通过。真实 `claude_agent_sdk` 包需要在阶段 3 接入 `agent.py` 时装上验证一遍类型是否完全一致。

### 文件说明（新增）

| 文件 | 作用 |
|---|---|
| [hooks.py](hooks.py) | PreToolUse/PostToolUse 护栏实现，`build_hook_matchers()` 供 `agent.py` 直接传给 `ClaudeAgentOptions(hooks=...)` |
| [mode_confirm.py](mode_confirm.py) | agent 在拿到用户确认后运行，写入一次性的模式切换标记文件 |
| [test_spec.md](test_spec.md) | PASS / 可自动修复 / 必须问用户 的判定规则（agent 只读） |
| [system_prompt.md](system_prompt.md) | 阶段 3 会直接喂给 `ClaudeAgentOptions(system_prompt=...)` 的完整闭环指令 |

## 关键决策

| 项 | 决定 |
|---|---|
| 认证 | `ANTHROPIC_API_KEY`（阶段 3 起需要） |
| 板子 FQBN | `esp32:esp32:esp32s3` |
| COM 口 | 运行时自动检测，检测不到则问用户 |
| 波特率 | 115200 |
| 串口读取时长 | 10 秒 |
| 迭代上限 | 5 轮（保护 flash 擦写寿命），由 `hooks.py` 强制 |
| 烧录/运行模式切换 | 板子无自动复位电路，需手动按键；每次切换都要人工确认后才能继续（阶段 1 用 `input()`，阶段 2 起 hooks.py 用一次性标记文件强制门禁，阶段 3 换成 `AskUserQuestion`） |
| Bash 命令白名单 | 只放行 arduino-cli / read_serial.py / mode_confirm.py / 基本文件查看命令，`hooks.py` 强制 |
| 判定文件只读 | `test_spec.md` / `agent.py` / `hooks.py` / `config.py` 禁止 agent 通过 Edit/Write 修改 |
