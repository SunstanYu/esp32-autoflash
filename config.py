"""Central configuration for the ESP32 auto-flash/debug loop.

As of the embedded-mcp migration, arduino-cli invocation, board FQBN
mapping, serial baud rate, COM-port detection, mode-switch markers, and the
flash iteration counter are no longer this repo's problem -- they live in
embedded-mcp's own boards.py/state.py, keyed by board id / port / project,
not by files in this directory. What's left here is just how to find and
launch that server, plus the couple of settings still specific to this
repo (which board, how many flashes per session, which model).
"""

import os

# --- embedded-mcp ---
# Local checkout, not a published package -- launched with this on PYTHONPATH
# (matches embedded-mcp's own README example) rather than requiring it be
# pip-installed into whatever environment runs this repo.
EMBEDDED_MCP_PATH = os.environ.get("EMBEDDED_MCP_PATH", "/Users/yujincheng/code/embedded-mcp")

# Board id from embedded-mcp/embedded_mcp/boards.py. Confirmed against the
# real hardware (not the generic "esp32s3_devkit" profile, which shares this
# board's FQBN family but defaults CDCOnBoot to Disabled -- Serial binds to
# the UART0 physical pins instead of native USB, and the serial-read step of
# this whole closed loop would silently come back empty):
#   CDCOnBoot=cdc   -- Serial rides native USB; the generic profile doesn't
#                      enable this, so USB serial reads nothing
#   USBMode=default -- TinyUSB; board re-enumerates under the Adafruit VID
#                      0x239A after flashing (embedded-mcp's flash tool
#                      handles this -- see reenumerates_after_flash)
#   FlashSize=8M    -- actual chip is 8MB; the generic profile assumes 4M
EMBEDDED_MCP_BOARD = os.environ.get("EMBEDDED_MCP_BOARD", "adafruit_feather_esp32s3_nopsram")

# Flash attempts per session before embedded-mcp's `flash` tool refuses
# outright (its own circuit breaker against an agent stuck in an edit-flash-
# still-broken loop, not a flash-wear limit -- see embedded-mcp/README.md).
FLASH_BUDGET = 100

# --- Agent ---
AGENT_MODEL = "sonnet"  # model alias; claude_agent_sdk resolves it via the CLI

# ★ per-site 模型覆盖（2026-10-18）。
#
# 【为什么要按调用点分】诊断占带故障 run 成本的一半（docs/2026-10-16-成本基线报告.md），
# 想量「诊断换小模型，决策质量掉不掉」，就得能只动诊断这一个变量 ——
# 全局换 AGENT_MODEL 会连 fixer / review 一起换，退化了说不清是谁的。
#
# 七个闭环调用点，和 cost.SITE_STAGE 的键一一对应（tests 钉住这一点）。
# 不 import cost：config 被一切模块 import，要保持轻、不引入环。
MODEL_SITES = ("fixer.fix", "fixer.probe_model_alive", "diagnose.decide", "review.review",
               "docs_rag.translate_query", "docs_rag.expand_query", "docs_rag.answer")


def _parse_model_map(raw: str) -> dict:
    """'diagnose.decide=haiku,fixer.fix=sonnet' → {'diagnose.decide': 'haiku', ...}。

    未知 site / 缺等号 / 空模型名一律【大声失败】，不静默忽略：拼错 site 的覆盖
    会无声失效，实验组跑完才发现诊断其实还是 sonnet —— 和 target.py 里
    「声明了等于没执行」（battery_mv_range 那次）是同一个形状。
    在 import 时就炸，run_eval 父进程第一个 case 之前就停。
    """
    out: dict = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        site, eq, model = item.partition("=")
        site, model = site.strip(), model.strip()
        if not eq or not model:
            raise SystemExit(f"ESP32_AUTOFLASH_MODEL_MAP 格式错：{item!r}，应为 <site>=<model>")
        if site not in MODEL_SITES:
            raise SystemExit(f"ESP32_AUTOFLASH_MODEL_MAP 里的未知调用点 {site!r}，可选：{MODEL_SITES}")
        out[site] = model
    return out


# 环境变量而不是 CLI 参数：run_eval 以子进程跑 run.py，环境变量天然透传，
# 一处签名不改；和 ESP32_AUTOFLASH_TARGET / _INTERACTIVE / _REVIEW 同一套约定。
# 不设 = 空 dict = 七处全走 AGENT_MODEL，与改动前逐字等价。
MODEL_BY_SITE: dict = _parse_model_map(os.environ.get("ESP32_AUTOFLASH_MODEL_MAP", ""))


def model_for(site: str) -> str:
    """某个调用点该用哪个模型。没覆盖就是 AGENT_MODEL。

    【运行时读模块全局，不在 import 时拷贝】—— 这样 tests monkeypatch
    config.AGENT_MODEL / MODEL_BY_SITE 对七处同时生效；若在调用点模块顶层
    `MODEL = config.model_for(...)`，monkeypatch 就会对它静默失效。
    site 写错直接 KeyError —— 但 docs_rag 的两处在 `except Exception` 里，
    会被吞成降级，所以真正的保险是 tests 的源码层断言（site 字面量 ==
    同函数 cost.record 的字面量），这里的 raise 只是第二道。
    """
    if site not in MODEL_SITES:
        raise KeyError(f"未知调用点 {site!r}，可选：{MODEL_SITES}")
    return MODEL_BY_SITE.get(site) or AGENT_MODEL

# --- Paths ---
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ★ B8：被测工程不再写死。判据与路径都来自 target.py 的档案，
# 用 ESP32_AUTOFLASH_TARGET 切换（默认 selftest = 自带的占位固件）。
# 这是「这套工具对别的项目管不管用」这个问题的前提条件。
import target as _target
_T = _target.current()
SKETCH_DIR = _T.sketch_dir
EMBEDDED_MCP_BOARD = os.environ.get("EMBEDDED_MCP_BOARD", _T.board)
# 授予 embedded-mcp 的目录边界。默认只给本仓库；换 target 时由档案显式放开。
ALLOW_ROOT = _T.allow_root or PROJECT_ROOT
