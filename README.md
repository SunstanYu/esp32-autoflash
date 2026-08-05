# esp32-autoflash

Claude Agent SDK 驱动的 ESP32 固件自动化调试闭环：编译 → 烧录 → 限时抓串口日志 → 分析 → 判定。通过则结束；不通过且可自动修复则改代码重编；烧录失败/硬件存疑/迭代超限则咨询用户。

设计运行在插了 ESP32-S3 开发板的本机（Windows），agent 与硬件同机，无需远程代理。

## 路线图

- [x] 阶段 1：`config.py` + `read_serial.py` + `board_utils.py` — 不带 agent，跑通「检测 COM → 编译 → 烧录 → 限时读日志」四件事
- [x] 阶段 2：`hooks.py` + `test_spec.md` + `system_prompt.md` — 判定规则与安全护栏
- [x] **阶段 3**（本次）：`agent.py` 接入真实 `claude-agent-sdk`，串起闭环
- [ ] 阶段 4：真机端到端跑通，用真实 sketch 调 PASS 条件，压测迭代收敛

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

> **勘误**：这里最初用一个自己手写的 mock `claude_agent_sdk` 验证过 15 个分支，全部通过——但那个 mock 是照着一份经小模型摘要过的网页文档编的（`HookContext`/`HookResult` dataclass、`HookMatcher(event=..., handler=..., match_tool=...)`），阶段 3 对照 SDK 真实源码后发现**这套 API 完全是错的**：真实的 hook 回调签名是 `async def h(input_data: dict, tool_use_id, context: dict) -> dict`，`HookMatcher` 只有 `matcher`/`hooks`/`timeout` 三个字段，返回值也不是 dataclass 而是 `{"hookSpecificOutput": {...}}` 形式的 dict。当时的"全部通过"只证明了我自己造的假 API 内部自洽，对真实集成没有任何保证。已经用真实包重写并重新验证，见下方。

### 文件说明（新增）

| 文件 | 作用 |
|---|---|
| [hooks.py](hooks.py) | PreToolUse/PostToolUse 护栏实现，`build_hook_matchers()` 供 `agent.py` 直接传给 `ClaudeAgentOptions(hooks=...)` |
| [mode_confirm.py](mode_confirm.py) | agent 在拿到用户确认后运行，写入一次性的模式切换标记文件 |
| [test_spec.md](test_spec.md) | PASS / 可自动修复 / 必须问用户 的判定规则（agent 只读） |
| [system_prompt.md](system_prompt.md) | 直接喂给 `ClaudeAgentOptions(system_prompt=...)` 的完整闭环指令 |
| [agent.py](agent.py) | 阶段 3 入口：配置 `ClaudeAgentOptions`（工具、hooks、`can_use_tool`、model），跑 `query()` 并打印消息流 |

## 阶段 3：agent.py 与真实 SDK 集成

### 这次做了什么

- 对照 [claude-agent-sdk-python](https://github.com/anthropics/claude-agent-sdk-python) 的真实源码（不是网页文档摘要）重写了 `hooks.py`：hook 回调是 `async def h(input_data, tool_use_id, context) -> dict`，`HookMatcher(matcher="Bash", hooks=[...])`，返回值是 `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"/"deny", ...}}` 或 `{}`（不表态）。
- 新增 [agent.py](agent.py)：读 `system_prompt.md`，配置 `ClaudeAgentOptions(tools=..., allowed_tools=..., permission_mode="default", hooks=hooks.build_hook_matchers(), can_use_tool=confirm_mode_switch, model="sonnet")`，用 `ClaudeSDKClient` 持久会话跑闭环（原因见下方"故障恢复循环"一节）。

### 人工确认烧录/运行模式的真正机制变了

阶段 2 的设想是"agent 调 `AskUserQuestion` 问用户，用户答完再跑 `mode_confirm.py`"。查完 SDK 源码后发现一个问题：CLI 是作为子进程跑的，`stdin`/`stdout` 是纯管道（`subprocess_cli.py` 里写死 `stdin=PIPE`），不是真实终端；`AskUserQuestion` 这个工具在这种无终端场景下具体怎么把问题递出来、怎么收到真人的回答，翻遍 SDK 源码、README、全部 examples 都没有任何说明或示例覆盖到。继续假设它"应该能用"风险太高——这恰好是整个项目最关键的安全点。

改用一个**已经验证确实可行**的机制兜底：`ClaudeAgentOptions.can_use_tool` 回调。官方 `examples/tool_permission_callback.py` 里就是直接在这个回调里同步调用 `input()` 等真实终端输入，这个回调运行在 `agent.py` 自己的 Python 进程里（不在 CLI 子进程里），所以能操作真实终端。设计如下：

- `hooks.py` 的 `guard_bash` 对**除 `mode_confirm.py` 调用之外**的每个 Bash 命令都给出明确的 `allow`/`deny`（不再是"不表态"）——因为 SDK 文档写明"PreToolUse hook 返回 allow 会跳过 `can_use_tool`"，必须明确表态才能不落到这层。
- `mode_confirm.py flash`/`run` 这两个命令特意留空（返回 `{}`），不放进 `allowed_tools`，这样它们会落到 `can_use_tool`。
- `agent.py` 里的 `confirm_mode_switch` 就是 `can_use_tool` 的实现：命令匹配到 `mode_confirm.py flash` 就打印提示、`input()` 阻塞等你在终端按回车确认已切到烧录模式，`run` 同理；其他任何落到这里的调用一律拒绝（fail-closed，说明 hooks.py 有遗漏，不是意料内路径）。

最初 `system_prompt.md` 还让 agent 先调 `AskUserQuestion` 问一句再跑 `mode_confirm.py`，指望它在无终端场景下也能用；2026-07-22 真机测试证实这个指望落空了（见下方"故障恢复循环"一节），后来把 `AskUserQuestion` 整个从工具列表里去掉了，`can_use_tool` 是这一步唯一的把关机制。

### 验证情况

这台 Mac 没有 arduino-cli、没接 ESP32、`python3` 默认是 3.9（SDK 要求 3.10+），所以做了这些验证：

1. 用 `gh repo clone` 拉了 `claude-agent-sdk-python` 真实源码，逐字段核对 `ClaudeAgentOptions`、`HookMatcher`、`HookJSONOutput`、`PermissionResultAllow/Deny`、`ToolUseBlock` 等类型定义，而不是依赖网页文档摘要（上面提到的阶段 2 那次踩坑就是没做这一步）
2. 用 Homebrew 装的 Python 3.12 建了个 venv，从源码把真实 `claude-agent-sdk` 包装了进去（PyPI 上装不了，Python 3.9 不满足 `>=3.10`）
3. 对着真实包重跑了 `hooks.py` 的离线单测（现在是 19 个分支：白名单、`mode_confirm.py` 直通、模式标记门禁/消耗、迭代计数封顶、串口锁、保护文件），全部通过
4. `agent.build_options()` 用真实 `ClaudeAgentOptions(...)` 实际构造了一次，没有任何字段名/类型错误
5. `agent.confirm_mode_switch` 单独测了四种情况（flash 确认、run 确认、非法命令、非法工具），`input()` 确实被正确调用、返回值类型正确

2026-07-22 已在 Windows + ESP32-S3 + COM12 上完成一次真实端到端测试，编译、烧录、复位、串口采集与判定均通过；详见 [E2E_TEST_REPORT_2026-07-22.md](E2E_TEST_REPORT_2026-07-22.md)。Windows 上 `python mode_confirm.py flash` 命令匹配及真实终端 `input()` 已验证可用。

### 故障恢复循环

那次真机测试也暴露了一个洞：首次烧录失败（`No serial data received`）之后，agent **没有循环**——`agent.py` 当时用的是一次性的 `query()` 函数，一轮响应打完整个进程就结束了，模型确实调用了 `AskUserQuestion` 问"要怎么办"，但没有任何通道能把你的回答喂回同一个 session。会话实际上卡死在那里，当天靠一个 agent.py 设计之外的脚本在会话外手动重跑才补上第二次烧录。

修法：

- `agent.py` 从一次性 `query()` 换成 `ClaudeSDKClient` 持久会话。`ClaudeSDKClient.query(prompt: str)` 直接接受字符串（不像 `query()` 函数配 `can_use_tool` 时需要绕道 streaming 模式），`receive_response()` 每次跑到一个 `ResultMessage` 就停，对应"一轮"。
- `system_prompt.md` 定了一个哨兵约定：真正结束时最后一行必须是 `AGENT_DONE: PASS` 或 `AGENT_DONE: STOP`，别的任何时候都不能出现这个字符串。
- `agent.py` 的 `main()` 循环：每轮结束检查有没有看到哨兵——看到就退出；没看到，说明模型是在等你的决定（烧录失败、迭代到上限、读数异常等 `test_spec.md` 里"必须停下问用户"的情况），这时候 `input()` 阻塞收集你的真实答复，通过 `client.query(你的答复)` 发回**同一个 session**，模型带着完整上下文继续判断——重试烧录、改代码、还是别的处理方式，由它根据你的答复决定，不再是写死的分支。
- `AskUserQuestion` 彻底从 `tools`/`allowed_tools` 里去掉了。前一版还留着它当"更友好的对话提示"，但既然已经证实它在无头模式下问出去接不到答案，继续留着只会让模型误以为有这条路可用。现在模型被明确告知：需要问用户时不要调用任何工具，直接写文字说明情况然后停下——这段文字会被原样展示给你，你的回复会原样喂回去。
- 烧录/运行模式切换（`mode_confirm.py`）不受影响，还是 `can_use_tool` 在同一个工具调用内部同步阻塞确认，不需要走这套"停下问、再回复"的机制。

这套机制没有在真机上跑过（需要真实的失败场景触发），逻辑本身用假的 `ClaudeSDKClient` 单测过：哨兵检测、"卡住等人"和"真正结束"两种情况的区分、本地 `stop`/`退出` 快捷终止，均通过。

## 关键决策

| 项 | 决定 |
|---|---|
| 认证 | `ANTHROPIC_API_KEY`（或已登录的 `claude` CLI 会话） |
| 模型 | `sonnet`（别名，`config.AGENT_MODEL`；崩溃栈分析要不要自动升 Opus 目前还没做，先按需要手动改这个值） |
| 板子 FQBN | `esp32:esp32:esp32s3` |
| COM 口 | 默认运行时自动检测；无法识别的 USB-UART 设备可通过 `ESP32_COM_PORT` 指定，例如 PowerShell 中执行 `$env:ESP32_COM_PORT = "COM12"` |
| 波特率 | 115200 |
| 串口读取时长 | 10 秒 |
| 迭代上限 | 5 轮（保护 flash 擦写寿命），由 `hooks.py` 强制 |
| 烧录/运行模式切换 | 板子无自动复位电路，需手动按键；`hooks.py` 门禁 + `agent.py` 的 `can_use_tool` 在真实终端上 `input()` 阻塞确认，双重保证每一轮都要重新确认 |
| Bash 命令白名单 | 只放行 arduino-cli / read_serial.py / mode_confirm.py / 基本文件查看命令，`hooks.py` 强制 |
| 判定文件只读 | `test_spec.md` / `agent.py` / `hooks.py` / `config.py` 禁止 agent 通过 Edit/Write 修改 |
| permission_mode | `"default"`，不用 `"bypassPermissions"`——后者会让 `mode_confirm.py` 调用也被自动放行，跳过 `can_use_tool` 的人工确认 |
| 判断/故障恢复对话 | `ClaudeSDKClient` 持久会话 + `AGENT_DONE: PASS`/`STOP` 哨兵；模型停下等你时不调用工具，直接写文字，`agent.py` 用 `input()` 收集回复后原样发回同一个 session |
