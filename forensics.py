"""板子取证：回答「链条上某一环到底成立没有」。

一次固件测试失败，中间隔着这么一条链：

    源码 → 编译 → 二进制 → 写进 flash → bootloader 选分区
         → CPU 执行 → 外设初始化 → 串口输出

闭环原本只观察【两头】：源码（诊断节点的 Read/Grep）和最后一环（串口）。
中间每一环都是【假定成立】的。而「串口是空的」这一个症状，
在整条链上有十几个可能的成因，判定层却把它们全部塌缩成「代码有问题」。

2026-09-20 实测：agent 花三轮查源码，结论「代码层面排除完毕」——
结论对，但理由是错的（引了一个源码里不存在的函数）。
真实原因是芯片停在 ROM 下载模式，应用一次都没跑。
而读回板上 app 分区与本地构建【逐字节一致】这一个事实，
当场就能排除「镜像损坏 / 烧错偏移 / 烧到了另一个槽」一整类假设。

【代价分两档，这是本模块最重要的设计】

  free        主机侧查询，【完全不碰板子】。随时可做。
  destructive 要走 esptool，而 esptool 【要求芯片进下载模式】——
              也就是【停掉正在运行的应用】。

第二档的名字不是危言耸听。2026-09-20 实测：一次 8KB 的 otadata 读取，
带 --after hard-reset，就把正在运行的应用干掉了，而且复位【救不回来】：

    取证前:  Feather ESP32_S3 No PSRAM  vid=9114   ← 应用在跑
    +1.5s ~ +12s:  USB JTAG_serial debug unit  vid=12346  ← 一直没回来

所以「只读」这个说法在这里是误导性的：它不写 flash，但它破坏被观察的对象。

【由此决定了接线方式】
不能把这些当成工具直接给模型自由调用 —— 它在第 1 轮调一次，
应用就没了，后面两轮读到的全是空串口，然后开始「修」一个不存在的问题。
那是 2026-09-20 白烧三轮那个剧本的、由模型自己捅出来的版本。

正确的接法是：【模型提议，图执行，而且只在终止路径上执行】。
这一轮本来就要结束了，破坏运行状态不再有代价，
取证结果直接附进给人的报告里。
"""
from __future__ import annotations

import glob
import hashlib
import os
import subprocess

# 每项取证：它回答什么问题，以及代价。给模型看的就是这份说明。
CATALOG = {
    "board_identity": {
        "代价": "free",
        "回答": "应用到底启动了没有。原生 USB 的板子，应用跑起来会接管 USB "
                "重新枚举成厂商 VID；仍是 Espressif ROM 的 VID 就说明应用从未运行。",
    },
    "verify_image": {
        "代价": "destructive",
        "回答": "板子上跑的是不是刚编的那个东西。「烧录成功」只表示写入被确认，"
                "不表示芯片会启动这个镜像——可能烧到了别的偏移，"
                "或者 otadata 指向另一个槽。不一致 = 一直在诊断没运行的源码。",
    },
    "partition_table": {
        "代价": "destructive",
        "回答": "板上实际的分区布局。构建假定一套、板子上是另一套时是【静默】的："
                "app 被写到 bootloader 不去看的偏移，或者 app 比槽还大。",
    },
    "otadata": {
        "代价": "destructive",
        "回答": "bootloader 选了哪个 app 槽，以及有没有发生过回滚。"
                "回滚在串口上【完全不可见】：新固件从没运行，老固件正常启动，"
                "所有日志都正常，唯一的异常是你的改动没生效。",
    },
}

_OTA_STATES = {                     # esp_ota_img_states_t
    0x0: "NEW", 0x1: "PENDING_VERIFY", 0x2: "VALID",
    0x3: "INVALID", 0x4: "ABORTED", 0xFFFFFFFF: "UNDEFINED",
}


def destructive(names) -> list[str]:
    return [n for n in names if CATALOG.get(n, {}).get("代价") == "destructive"]


# ───────────────────────────────────────────────── 免费的那档

def board_identity() -> dict:
    """主机侧查 USB 描述符。不和板子通信，所以没有任何副作用。"""
    try:
        from serial.tools import list_ports
    except Exception as e:
        return {"错误": f"pyserial 不可用：{e}"}
    rows = []
    for p in list_ports.comports():
        if p.vid is None:
            continue
        rows.append({"端口": p.device, "厂商": p.manufacturer, "产品": p.product,
                     "VID:PID": f"{p.vid:04X}:{p.pid:04X}"})
    if not rows:
        return {"结论": "USB 上没有任何串口设备 —— 芯片可能进了深睡（USB 外设掉电）"}
    return {"设备": rows}


# ───────────────────────────────────────────────── 破坏性的那档

def _esptool() -> str | None:
    c = glob.glob(os.path.expanduser(
        "~/Library/Arduino15/packages/esp32/tools/esptool_py/*/esptool"))
    return sorted(c)[-1] if c else None


def _read_flash(port: str, offset: int, size: int, out: str) -> str | None:
    """返回错误串，成功返回 None。"""
    tool = _esptool()
    if not tool:
        return "找不到 esptool"
    # --after no-reset：实测 hard-reset 也带不出下载模式，
    # 与其假装帮了忙，不如如实让报告告诉人「需要按 RESET」。
    r = subprocess.run([tool, "--port", port, "--chip", "esp32s3",
                        "--after", "no-reset", "read-flash",
                        hex(offset), hex(size), out],
                       capture_output=True, text=True, timeout=300)
    return None if r.returncode == 0 else (r.stderr or r.stdout)[-400:]


def _gen_part() -> str | None:
    c = glob.glob(os.path.expanduser(
        "~/Library/Arduino15/packages/esp32/hardware/esp32/*/tools/gen_esp32part.py"))
    return sorted(c)[-1] if c else None


def partition_table(port: str, tmp: str) -> dict:
    """读 0x8000 的分区表并解码。"""
    binf = os.path.join(tmp, "part.bin")
    err = _read_flash(port, 0x8000, 0xC00, binf)
    if err:
        return {"错误": err}
    gp = _gen_part()
    if not gp:
        return {"错误": "找不到 gen_esp32part.py"}
    r = subprocess.run(["python3", gp, binf], capture_output=True, text=True)
    rows = [l for l in r.stdout.splitlines()
            if l and not l.startswith("#") and "," in l]
    return {"分区": rows} if rows else {"错误": (r.stderr or r.stdout)[-300:]}


def otadata(port: str, tmp: str) -> dict:
    import struct
    binf = os.path.join(tmp, "ota.bin")
    err = _read_flash(port, 0xE000, 0x2000, binf)
    if err:
        return {"错误": err}
    with open(binf, "rb") as f:
        d = f.read()
    out = []
    for i, off in enumerate((0, 0x1000)):
        seq, = struct.unpack("<I", d[off:off + 4])
        st, = struct.unpack("<I", d[off + 24:off + 28])
        out.append({"扇区": i,
                    "ota_seq": "空" if seq == 0xFFFFFFFF else seq,
                    "ota_state": _OTA_STATES.get(st, f"0x{st:x}")})
    rolled = any(x["ota_state"] == "INVALID" for x in out)
    return {"扇区": out,
            "结论": ("有槽被标记为 INVALID —— 发生过回滚，"
                     "新固件从没运行，这就是「改动没生效」的原因"
                     if rolled else
                     "没有 PENDING_VERIFY / INVALID，本次启动未经过回滚判定")}


def verify_image(port: str, tmp: str, build_bin: str, offset: int = 0x10000) -> dict:
    """读回 app 分区，和本地构建逐字节比。"""
    if not build_bin or not os.path.exists(build_bin):
        return {"错误": f"本地构建产物不存在：{build_bin}"}
    local = open(build_bin, "rb").read()
    onb = os.path.join(tmp, "app.bin")
    err = _read_flash(port, offset, len(local), onb)
    if err:
        return {"错误": err}
    got = open(onb, "rb").read()
    same = got[:len(local)] == local
    n = 0
    if not same:
        for a, b in zip(got, local):
            if a != b:
                break
            n += 1
    return {
        "偏移": hex(offset), "本地字节数": len(local),
        "板上镜像头": got[:4].hex(),
        "一致": same,
        "前几字节相同": None if same else n,
        "本地 sha256": hashlib.sha256(local).hexdigest()[:16],
        "结论": ("板上跑的就是本地这份构建 —— 可以排除「镜像损坏 / 烧错偏移 / "
                 "烧到了另一个槽」这一整类"
                 if same else
                 "★ 板上镜像与本地构建【不一致】—— 之前所有基于源码的诊断都建立在"
                 "一个错误前提上：你诊断的这份代码根本没在板子上运行"),
    }


def run(names, *, port: str | None, build_bin: str | None = None,
        log=print) -> dict:
    """执行一组取证。只在终止路径上调用 —— 破坏性那档会停掉运行中的应用。"""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="forensics-")
    out: dict = {}
    for n in names:
        if n not in CATALOG:
            out[n] = {"错误": "未知的取证项"}
            continue
        log(f"   [取证] {n} …")
        try:
            if n == "board_identity":
                out[n] = board_identity()
            elif not port:
                out[n] = {"错误": "拿不到串口，跳过"}
            elif n == "partition_table":
                out[n] = partition_table(port, tmp)
            elif n == "otadata":
                out[n] = otadata(port, tmp)
            elif n == "verify_image":
                out[n] = verify_image(port, tmp, build_bin or "")
        except Exception as e:            # 取证失败绝不能让整跑崩掉
            out[n] = {"错误": f"{type(e).__name__}: {e}"}
    return out
