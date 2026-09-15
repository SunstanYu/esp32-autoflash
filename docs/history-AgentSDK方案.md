# 历史存档：Claude Agent SDK 方案（已废弃）

> ⛔ **本文描述的是 2026-07 → 2026-09 的旧架构，已于 2026-09-14 被 LangGraph 状态机取代。**
> 当前架构见项目根目录 [README.md](../README.md)。
>
> 保留原因：① 记录了 Phase 1–3 的完整演进（含迁移到 embedded-mcp 那一步）；
> ② 判定规则、护栏设计、踩坑记录大部分仍然有效，只是承载框架换了；
> ③ 废弃理由本身是架构决策素材——核心是「闭环的终止条件被交给了模型」。
>
> 下文保持废弃时原样，不再更新。

---

# esp32-autoflash

Claude Agent SDK 驱动的 ESP32 固件自动化调试闭环：编译 → 烧录 → 限时抓串口日志 → 分析 → 判定。通过则结束；不通过且可自动修复则改代码重编；烧录失败/硬件存疑/预算超限则咨询用户。

硬件操作（检测板子、编译、烧录、读串口）现在通过 [embedded-mcp](https://github.com/SunstanYu/embedded-mcp)（本机独立项目，`/Users/yujincheng/code/embedded-mcp`）完成，不再是这个仓库自己拿 Bash 直接调 `arduino-cli`——见下方"迁移到 embedded-mcp"一节。阶段 1-3 的历史记录原样保留在下面，但里面提到的 `board_utils.py`/`read_serial.py`/`mode_confirm.py`/`interaction.py`/`phase1_verify.py` 已在迁移中删除，职责转移给了 embedded-mcp。

设计运行在插了 ESP32-S3 开发板的本机（Windows），agent 与硬件同机，无需远程代理。

## 路线图

- [x] 阶段 1：`config.py` + `read_serial.py` + `board_utils.py` — 不带 agent，跑通「检测 COM → 编译 → 烧录 → 限时读日志」四件事
- [x] 阶段 2：`hooks.py` + `test_spec.md` + `system_prompt.md` — 判定规则与安全护栏
- [x] 阶段 3：`agent.py` 接入真实 `claude-agent-sdk`，串起闭环
- [x] **阶段 3.5**（本次）：迁移到 [embedded-mcp](https://github.com/SunstanYu/embedded-mcp)，硬件操作从自建 Bash 封装换成 MCP 工具
- [ ] 阶段 4：真机端到端跑通迁移后的新架构，用真实 sketch 调 PASS 条件，压测预算收敛

## 阶段 1：范围与用法（历史记录 —— 相关文件已在阶段 3.5 移除）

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

### 文件说明（当时的状态，多数已在阶段 3.5 移除，见文末"现在实际的文件"）

| 文件 | 作用 |
|---|---|
| `config.py` | 所有可调参数（FQBN、波特率、串口读取时长、迭代上限等）—— 这些字段本身已不存在，见文末 |
| `board_utils.py`（已移除） | `arduino-cli` 的薄封装：检测板子 / 编译 / 烧录 |
| `read_serial.py`（已移除） | 限时读串口，可独立作为 CLI 使用（`python read_serial.py --port COM5`） |
| `phase1_verify.py`（已移除） | 阶段 1 的四步验证入口 |
| `interaction.py`（已移除） | 烧录/运行模式切换的人工确认点（阶段 3 会换成 `AskUserQuestion`） |
| [sketch/sketch.ino](sketch/sketch.ino) | 阶段 1 用的最小测试 sketch（启动打印 `BOOT_OK`，之后每秒打印 `alive`）—— 唯一还在用的 |

## 阶段 2：范围与设计（历史记录 —— `mode_confirm.py` 已在阶段 3.5 移除）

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

### 文件说明（新增，当时的状态 —— `hooks.py`/`agent.py` 内容已在阶段 3.5 大改，见文末）

| 文件 | 作用 |
|---|---|
| [hooks.py](hooks.py) | 当时：PreToolUse/PostToolUse 护栏实现（迭代计数、串口锁、模式标记全部靠解析 Bash 命令字符串） |
| `mode_confirm.py`（已移除） | agent 在拿到用户确认后运行，写入一次性的模式切换标记文件 |
| [test_spec.md](test_spec.md) | PASS / 可自动修复 / 必须问用户 的判定规则（agent 只读）—— 至今仍在用 |
| [system_prompt.md](system_prompt.md) | 直接喂给 `ClaudeAgentOptions(system_prompt=...)` 的完整闭环指令 —— 至今仍在用，内容已随阶段 3.5 更新 |
| [agent.py](agent.py) | 当时：配置 `ClaudeAgentOptions`（工具、hooks、`can_use_tool`、model），跑 `query()` 并打印消息流 |

## 阶段 3：agent.py 与真实 SDK 集成（历史记录 —— `can_use_tool`/`confirm_mode_switch` 已在阶段 3.5 移除，见下）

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

## 阶段 3.5：迁移到 embedded-mcp

### 为什么迁移

自建的 `board_utils.py`（薄封装 `arduino-cli`）+ `hooks.py`（正则匹配 Bash 命令字符串来分辨"这是不是烧录"）+ 项目根目录下的 `.iteration_count`/`.serial_lock`/`.mode_*_confirmed` 标记文件，这套机制能跑，但有两个结构性问题：一是状态全部按"项目目录"分区，插第二块板或开第二个项目就会撞车（两块板共用同一份 `.serial_lock`，等于没锁）；二是"能不能执行"完全靠字符串前缀匹配，模型的命令措辞稍有出入（引号、参数顺序、绝对路径）就可能被误拦或者漏拦。

`embedded-mcp` 是同一个人此前独立测试过的 MCP server，专门解决这两个问题：状态按"端口"（串口锁、模式标记）和"项目路径的哈希"（烧录预算）分别存放而不是混在一起；工具是结构化参数（`flash(reason: str)`）而不是原始 shell 字符串，`hooks.py` 只需要匹配工具名，不用再猜命令内容。它还预置了多块板子的档案（ESP32-S3 两种变体、RP2040、Arduino Uno）和"新增工具链只需继承一个 Backend，不用重新实现任何护栏"的分层设计——为以后这个 agent 框架扩展到其他开发板留了口子。

### 具体改了什么，为什么（详细版记录在 vault）

- **`agent.py`**：新增 `mcp_servers={"embedded": {...}}`（stdio 方式启动 `python -m embedded_mcp serve --project sketch/ --board adafruit_feather_esp32s3_nopsram --budget 5`）。移除了 `can_use_tool`/`confirm_mode_switch`——它存在的唯一理由是拦截 `mode_confirm.py` 这个 Bash 命令等真人确认，而 `mode_confirm.py` 已经不存在了：embedded-mcp 的 `flash` 工具在需要人工进下载模式时会直接在返回里告诉模型"让用户在**他们自己的终端**运行 `embedded-mcp confirm <port>`"，这是一个完全在 agent 会话之外发生的动作，agent 这边不需要、也没有工具调用可拦。真正需要人决策的地方（烧录失败、预算用尽）继续走已有的 `ClaudeSDKClient` 故障恢复循环——这套机制没变，因为它解决的是"模型需要真人回答问题"，跟硬件操作走不走 MCP 无关。
- **`hooks.py`**：整个重写。旧版管的迭代计数、串口锁、模式标记全部删除（转移给 embedded-mcp 自己的 `~/.embedded-mcp/`），新版只做三件事：① 显式允许 `mcp__embedded__{status,compile,read_serial,flash}`；② 显式拒绝 `mcp__embedded__erase_flash`（embedded-mcp 自己的 smoke test 跑出来 3 个失败，都在 `erase_flash` 的两程确认流程里，这个阶段也用不上擦除，先拦住）；③ 把 `guard_bash` 收紧成只放行基本查看命令，任何提到 `arduino-cli`/`esptool`/`idf.py` 的 Bash 命令一律拒绝——embedded-mcp 自己的 server instructions 也告诉模型"别用 Bash 绕过我"，但那只是提示词，不是强制，真正的强制在这里。
- **`config.py`**：删掉了 `FQBN`/`ARDUINO_CLI`/`BAUD_RATE`/`COM_PORT`/`MAX_ITERATIONS` 等一整批现在没人读的字段，换成 `EMBEDDED_MCP_PATH`（本机独立仓库的路径，用于 `PYTHONPATH`）、`EMBEDDED_MCP_BOARD`（板型 id）、`FLASH_BUDGET`。
- **删除的文件**：`board_utils.py`、`read_serial.py`、`mode_confirm.py`、`interaction.py`、`phase1_verify.py`——全部功能被 embedded-mcp 的对应工具/命令取代（`compile`/`flash`/`read_serial`/`embedded-mcp confirm`/`embedded-mcp doctor`）。
- **`system_prompt.md`**：把所有 `arduino-cli`/`mode_confirm.py`/`read_serial.py` 的 Bash 命令描述换成 `status`/`compile`/`flash`/`read_serial` 四个 MCP 工具，加了 `flash` 的 `reason` 必填参数、以及"工具返回要求确认下载模式时怎么转告用户"的具体措辞。
- **`requirements.txt`**：去掉 `pyserial`（串口读取现在是 embedded-mcp 的依赖，不是这个仓库的）。

### 验证情况

这台 Mac 没接硬件，所以验证限定在"不需要真板子"的范围：

1. 用 `gh repo clone` 拉了官方 `mcp` Python SDK 源码核对过 API 现状（v2 把 `FastMCP` 改名成了 `MCPServer`），但**embedded-mcp 本身没有用这个官方包**——它是一份手写的 JSON-RPC 实现（`protocol.py`），所以官方 SDK 的 API 变动跟这次迁移其实没关系，核对它纯粹是走了一次弯路，记录下来提醒自己下次先确认目标项目到底依赖了什么。
2. 读了 embedded-mcp 全部源码（`tools.py`/`state.py`/`mrtr.py`/`boards.py`/`backends/`），理解了它的护栏设计（原子 reserve/commit 预算、`flock` 真实文件锁、HMAC 签名的两程确认 state）。
3. 跑了 embedded-mcp 自己的 `tests/smoke.py`（19 项，不碰硬件）：**16 项通过，3 项失败**，全部集中在 `erase_flash` 的 MRTR 两程确认流程（声明 elicitation 能力后 `input_required` 没有正确返回、确认词错误不会再问一次、用户拒绝后没有正确终止）。这是 embedded-mcp 自己的既有 bug，不是这次迁移引入的，已经用 `hooks.py` 显式拒绝 `erase_flash` 绕开，但 upstream 的 bug 本身还没修。
4. **真实端到端调用**（不是单测，是真的 `ClaudeSDKClient` + 真实 API key 跑了一次）：`agent.py` 的 `build_options()` 接上真实 `mcp_servers` 配置后，模型成功调用了 `mcp__embedded__status` 和 `mcp__embedded__compile`，`compile` 返回了真实的编译结果（程序存储 351366/2097152 字节，16.8%），跟 embedded-mcp 自己 smoke test 的编译结果完全一致。这确认了：MCP 工具名的真实格式是 `mcp__<server_name>__<tool_name>`（`mcp__embedded__compile`，SDK 源码和文档都没写这个格式，是靠真实调用观察到的）；embedded-mcp 手写的 JSON-RPC 协议层跟 `claude` CLI 的 MCP 客户端确实能正常握手通信；`hooks.py` 新写的 `guard_mcp_tool` 显式 allow 确实生效，不需要 `allowed_tools` 兜底。
5. `hooks.py` 离线单测（14 个分支：四个 embedded-mcp 工具的允许、`erase_flash` 拒绝、未知 MCP 工具兜底拒绝、Bash 里三种工具链关键词拦截、基本命令放行、非白名单拒绝、保护文件拦截），全部通过。

**没有验证、需要真机确认的**：

- `flash`/`erase_flash`（除了确认后者被拒绝）、`read_serial` 三个工具都没碰过真实硬件。
- **一个值得注意的矛盾**：`adafruit_feather_esp32s3_nopsram` 这个板型 id 在 embedded-mcp 里标的是 `auto_download_mode=True`（"实测 esptool 能自己触发下载模式复位，不用人按 BOOT"），`status` 也确实回报"需要人工进下载模式：false"。但 2026-07-22 那次真机端到端测试（阶段 3，见上）明确记录了首次烧录握手失败、需要人工按 BOOT/RESET 才能成功——当时用的是通用 `esp32:esp32:esp32s3` FQBN，不是现在配的这个 Adafruit Feather 变体。这次迁移**没有**重新拿真板子验证过，所以现在不知道：换成正确的板型 id 之后，esptool 的自动复位是不是真的就不需要人工介入了，还是那次失败另有原因（连接刚建立、时序问题）跟板型无关。下次接上真板子时，第一件事应该是跑一次 `flash` 看它会不会直接要求人工确认——如果 `auto_download_mode=True` 站不住，需要回 `embedded-mcp`（另一个仓库）把这块板的档案改成 `False`。

### 现在实际的文件

| 文件 | 作用 |
|---|---|
| [config.py](config.py) | 可调参数：`EMBEDDED_MCP_PATH`/`EMBEDDED_MCP_BOARD`/`FLASH_BUDGET`/`AGENT_MODEL`/路径 |
| [hooks.py](hooks.py) | PreToolUse 护栏：允许 4 个 embedded-mcp 工具、拒绝 `erase_flash`、拒绝直接调工具链的 Bash、保护判定文件 |
| [agent.py](agent.py) | 配置 `ClaudeAgentOptions`（工具、hooks、`mcp_servers`、model），`ClaudeSDKClient` 持久会话 + 故障恢复循环 |
| [test_spec.md](test_spec.md) | PASS / 可自动修复 / 必须停下问用户 的判定规则（agent 只读） |
| [system_prompt.md](system_prompt.md) | 完整闭环指令：`status → compile → flash → read_serial → 判定`，四个 MCP 工具 + 对话哨兵约定 |
| [sketch/sketch.ino](sketch/sketch.ino) | 测试 sketch |
| [E2E_TEST_REPORT_2026-07-22.md](E2E_TEST_REPORT_2026-07-22.md) | 迁移前架构的真机测试记录，保留作历史参考 |
| `/Users/yujincheng/code/embedded-mcp`（另一仓库） | 实际的硬件操作层：`status`/`compile`/`flash`/`read_serial`/`erase_flash` 五个 MCP 工具 + `confirm`/`doctor`/`reset-budget` 三个人工 CLI 命令 |

## 关键决策

| 项 | 决定 |
|---|---|
| 认证 | `ANTHROPIC_API_KEY`（或已登录的 `claude` CLI 会话） |
| 模型 | `sonnet`（别名，`config.AGENT_MODEL`；崩溃栈分析要不要自动升 Opus 目前还没做，先按需要手动改这个值） |
| 硬件操作方式 | 通过 `embedded` MCP server 的工具（`status`/`compile`/`flash`/`read_serial`/`erase_flash`），不再是这个仓库自己拿 Bash 调 `arduino-cli` |
| 板型 | `adafruit_feather_esp32s3_nopsram`（`config.EMBEDDED_MCP_BOARD`），FQBN、波特率、串口检测全部由 embedded-mcp 的 `boards.py` 决定，这个仓库不再管 |
| 烧录预算 | 5 次（`config.FLASH_BUDGET`），由 embedded-mcp 按项目路径的哈希强制，熔断器性质（防失控循环，不是 flash 寿命保护） |
| 烧录/运行模式切换 | 由 embedded-mcp 的 `flash` 工具按板型档案的 `auto_download_mode` 自行判断要不要拦；需要时会让模型转告用户去**另一个终端**运行 `embedded-mcp confirm <port>`，agent 这边没有工具调用可拦，故没有 `can_use_tool` 了（见上方"迁移到 embedded-mcp"一节；`auto_download_mode` 对这块板是否成立还没在真机上验证，见上方"没有验证"） |
| Bash 命令白名单 | 只放行基本文件查看命令；任何提到 arduino-cli/esptool/idf.py 的命令一律拒绝，`hooks.py` 强制 |
| 判定文件只读 | `test_spec.md` / `agent.py` / `hooks.py` / `config.py` 禁止 agent 通过 Edit/Write 修改 |
| permission_mode | `"default"`；配合 `hooks.py` 对 Bash / Edit / embedded-mcp 工具的显式 allow/deny，不需要 `can_use_tool` 兜底了 |
| 判断/故障恢复对话 | `ClaudeSDKClient` 持久会话 + `AGENT_DONE: PASS`/`STOP` 哨兵；模型停下等你时不调用工具，直接写文字，`agent.py` 用 `input()` 收集回复后原样发回同一个 session |
