# ESP32-S3 端到端测试记录（2026-07-22）

## 测试目标

验证从 Claude Agent SDK 启动、Arduino 编译、人工切换烧录模式、COM12 烧录、人工复位、串口采集到 PASS 判定的完整链路，并明确自动化 agent、Codex 调度层与用户人工操作之间的职责边界。

## 测试环境

- 操作系统：Windows
- Conda 环境：`agent`
- Python：3.11.15
- Claude Agent SDK：0.2.125
- 内置 Claude Code CLI：2.1.217
- Arduino CLI：1.5.1
- ESP32 core：3.3.3
- 目标板：ESP32-S3，revision v0.2，8 MB Flash
- 串口：COM12，CP210x USB to UART Bridge
- FQBN：`esp32:esp32:esp32s3`
- 串口波特率：115200

API Key 仅通过环境变量提供，测试过程和本文档均未记录密钥内容。

## 执行过程

1. 拉取远程 `main`，从 `28bad68` 快进到 `da2ea6d`。
2. 在 `agent` 环境安装 `requirements.txt`，补齐 `pyserial 3.5`。
3. 完成离线检查：Python 编译、`agent.build_options()`、Pre/Post hooks 构造和 `pip check` 均通过。
4. 发起最小 Claude 请求，成功返回 `SDK_OK`，确认 SDK、API Key 和账户额度可用。
5. 检测到 COM12，但 Arduino CLI 将 CP210x 设备标为 `Unknown`，因此原有 `matching_boards` 自动检测逻辑不能选中端口。本次通过 `ESP32_COM_PORT=COM12` 指定端口。
6. 首次启动 `agent.py` 时发现新版 SDK 兼容问题：配置 `can_use_tool` 后，普通字符串 prompt 会触发 `ValueError: can_use_tool callback requires streaming mode`。将初始 prompt 改为 `AsyncIterable` 后恢复运行。
7. 项目 agent 读取 `test_spec.md` 和 sketch，并成功调用 Arduino CLI 编译。
8. 用户按 BOOT/RESET 时序切换到下载模式；首次上传握手失败，错误为 `Failed to connect to ESP32-S3: No serial data received`。
9. 按安全规则停止自动重试。用户重新执行 BOOT/RESET 后，第二次上传成功；所有写入区段均通过 Hash 校验。
10. 用户按 RESET/EN 切回运行模式。首次 10 秒采集持续收到 `alive`，但因监听启动较晚错过 `BOOT_OK`。
11. 开启 60 秒监听并由用户再次复位，成功捕获完整启动日志、一次 `BOOT_OK` 和持续 `alive`。

## 最终串口证据

关键输出如下：

```text
rst:0x1 (POWERON),boot:0x9 (SPI_FAST_FLASH_BOOT)
...
BOOT_OK
alive
alive
alive
```

采集窗口内：

- 串口输出非空；
- `BOOT_OK` 至少出现一次；
- `alive` 持续出现；
- 未出现 `Guru Meditation`、`panic`、`abort()` 或 `Backtrace`；
- 仅在人工 RESET 后出现一次正常的 `rst:0x1 (POWERON)`，没有重复启动或异常复位环。

结论：**PASS**。

## 本次发现与修改

### 1. Claude Agent SDK streaming prompt 兼容

`can_use_tool` 需要 streaming mode。`agent.py` 现通过异步生成器发送初始用户消息，避免新版 SDK 在会话开始时直接抛出 `ValueError`。

### 2. 串口配置可移植性

不再把本机 COM12 硬编码进仓库。可用环境变量指定端口：

```powershell
$env:ESP32_COM_PORT = "COM12"
python agent.py
```

未设置时仍沿用 Arduino CLI 自动检测。

### 3. 正常复位误判

原规则把任意 `rst:0x` 都视为崩溃。ESP32 在正常上电或人工 RESET 后也会输出一次该字段，因此规则调整为：单次人工复位记录允许；同一窗口中反复出现复位和启动标志才判为异常复位环。

## 调用主体与职责边界

### 项目 agent 发起的操作

`agent.py` 运行期间，终端中带 `[tool]` 的调用由 Claude Agent SDK 内的项目 agent 发起，包括读取测试规则和 sketch、编译、检测端口、首次上传、分析上传失败以及尝试询问用户。

### Codex 调度层发起的操作

环境创建、依赖安装、Git 更新、SDK 冒烟测试、兼容修复、启动项目 agent，以及项目 agent 会话结束后的第二次上传和串口采集由 Codex 直接调度。

### 用户执行的操作

BOOT/RESET 下载模式切换、失败后的再次切换、烧录后的 RESET/EN 和监听窗口内复位均由用户在实体板上执行。

## 尚未解决的问题

烧录失败后，项目 agent 确实调用了 `AskUserQuestion`，但当前无头 SDK/CLI 管道没有把它变成可等待用户回答的双向交互。当前 `_prompt_stream()` 只发送初始消息，`query()` 完成后进程正常退出，无法接收用户的“重试”并恢复原 session。

烧录模式的硬门禁仍然有效，因为 `mode_confirm.py` 会落入 `can_use_tool`，由运行在真实 Python 终端中的 `input()` 阻塞确认。但错误恢复需要后续改为 `ClaudeSDKClient` 持久会话，或实现一个本地交互工具，把用户选择作为工具结果返回给同一个 agent session。

## 后续建议

1. 用 `ClaudeSDKClient` 或本地交互工具实现真正的双向故障恢复。
2. 增加 Windows 集成测试，覆盖 COM 端口、命令引号和 BOOT/RESET 确认路径。
3. 为 hooks、streaming prompt 和复位日志判定增加自动化测试。
4. 在 README 中补充 `ESP32_COM_PORT` 的配置示例。
