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
