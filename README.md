# esp32-autoflash

Claude Agent SDK 驱动的 ESP32 固件自动化调试闭环：编译 → 烧录 → 限时抓串口日志 → 分析 → 判定。通过则结束；不通过且可自动修复则改代码重编；烧录失败/硬件存疑/迭代超限则咨询用户。

设计运行在插了 ESP32-S3 开发板的本机（Windows），agent 与硬件同机，无需远程代理。

## 路线图

- [x] **阶段 1**（本次）：`config.py` + `read_serial.py` + `board_utils.py` — 不带 agent，跑通「检测 COM → 编译 → 烧录 → 限时读日志」四件事
- [ ] 阶段 2：`hooks.py` + `test_spec.md` + `system_prompt.md` — 判定规则与安全护栏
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

## 关键决策

| 项 | 决定 |
|---|---|
| 认证 | `ANTHROPIC_API_KEY`（阶段 3 起需要） |
| 板子 FQBN | `esp32:esp32:esp32s3` |
| COM 口 | 运行时自动检测，检测不到则问用户 |
| 波特率 | 115200 |
| 串口读取时长 | 10 秒 |
| 迭代上限 | 5 轮（保护 flash 擦写寿命） |
| 烧录/运行模式切换 | 板子无自动复位电路，需手动按键；每次切换都要人工确认后才能继续（阶段 1 用 `input()`，阶段 3 换 `AskUserQuestion`） |
