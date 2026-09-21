"""soak 判据：四种返回形状归一、单窗致命类、跨窗趋势与静默。

全是纯函数，手写窗口序列喂进去 —— 不碰 MCP、不碰硬件、不用随机数
（确定可复现优先于统计纯洁）。
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import soak_judge as sj                           # noqa: E402
import soak_spec                                  # noqa: E402

SPEC = soak_spec.load(str(ROOT / "soak_specs" / "starved-tasks.yaml"))

SUP = "[SUPERV] stack_free sensor=2576 storage=4760 net=6920 superv=2160  heap=182088 min=179252"
SOIL = "Soil moisture raw value: 75"
BAT = "[BAT] RAW=563 Vbat=1.361 V"


def ok(idx, body, *, lines=None, crash=(), n_rst=0, phase="steady", secs=60.0):
    return sj.observe(
        {"输出": body, "行数": lines if lines is not None else body.count("\n") + 1,
         "客观统计": {"输出为空": not body, "崩溃关键字命中": list(crash),
                      "复位标记出现次数": n_rst}},
        idx=idx, phase=phase, requested_s=secs, wall_s=secs)


def healthy(idx, heap=182000, sensor=2576):
    """一个健康窗口：supervisor ×12、传感器 ×2、电池 ×2（60s 窗）"""
    body = "\n".join(
        [f"[SUPERV] stack_free sensor={sensor} storage=4760 net=6920 superv=2160"
         f"  heap={heap} min={heap - 3000}"] * 12 + [SOIL, BAT] * 2)
    return ok(idx, body)


# ══════════════════════════════════════════ 四种返回形状

print("四种返回形状归一")
check("正常 → ok", ok(0, SUP).shape, "ok")
check("检测不到开发板 → absent",
      sj.observe({"拒绝原因": "检测不到开发板"}, idx=0, phase="steady",
                 requested_s=60, wall_s=60).shape, "absent")
check("读串口失败 → absent",
      sj.observe({"拒绝原因": "读串口失败"}, idx=0, phase="steady",
                 requested_s=60, wall_s=60).shape, "absent")
# ★ 串口被占是【我们这套东西自己的问题】，不能记成固件异常
check("串口已被占用 → busy（不是固件的问题）",
      sj.observe({"拒绝原因": "串口已被占用"}, idx=0, phase="steady",
                 requested_s=60, wall_s=60).shape, "busy")

# ★ 第三种形状：serialio 的 try 只有 finally 没有 except，
#   采集中途设备消失时 OSError 穿透，兜底成只有「错误」键的返回。
#   没有 拒绝原因/输出/行数/客观统计 —— 不显式处理就 KeyError
_e = sj.observe({"错误": "工具内部异常：OSError(6)", "该怎么办": "不要重试"},
                idx=0, phase="steady", requested_s=60, wall_s=12)
check("工具内部异常 → error，不 KeyError", _e.shape, "error")
check("error 窗口不可判（不是「未命中」）", _e.judgable, False)

print("\n截断解析")
_t = ok(0, "…（已省略前 1234 字符）\nhalf-a-line cut here\n" + SUP)
check("识别出截断", _t.truncated, True)
check("记下丢了多少字符", _t.dropped_chars, 1234)
# ★ 按【字符】切的，留下来的第一行是残行。不丢掉它，
#   形状差分每个窗口都会多出一条「从没见过的形状」
check("残行被丢弃", "half-a-line" in _t.body, False)
check("截断窗口不可判", _t.judgable, False)

# ★ 「键不存在」才回退正文，「键存在且为 0」是权威答案。
# judge.py 那个 `or` 的坑：权威来源说 0，却掉进正文回退分支重数一遍。
_z = sj.observe({"输出": "rst:0xb (X) rst:0xb (X) rst:0xb (X)", "行数": 1,
                 "客观统计": {"复位标记出现次数": 0}},
                idx=0, phase="steady", requested_s=60, wall_s=60)
check("全量说 0 就是 0，不回退正文重数", _z.n_reset, 0)
check("口径标注为全量", _z.reset_src, "全量统计")
_m = sj.observe({"输出": "rst:0xb (X) rst:0xb (X)", "行数": 1, "客观统计": {}},
                idx=0, phase="steady", requested_s=60, wall_s=60)
check("键缺失时才回退正文", _m.n_reset, 2)
check("回退时标注口径", "正文" in _m.reset_src, True)

# ══════════════════════════════════════════ 单窗致命类

print("\n单窗致命判据")
check("崩溃关键字（全量）→ 致命",
      [f.kind for f in sj.judge_window(ok(0, "boom", crash=["Guru Meditation"]), SPEC)],
      ["crash"])
check("致命标记 → 致命",
      [f.kind for f in sj.judge_window(ok(0, SUP + "\n[SUPERV] ⚠ sensor task stalled"), SPEC)],
      ["marker"])
check("健康窗口 → 无", sj.judge_window(healthy(0), SPEC), [])

_loop = ok(0, "rst:0xb (TG0WDT_CPU_RESET),boot:0x8 (X)\nx\n"
              "rst:0xb (TG0WDT_CPU_RESET),boot:0x8 (X)", n_rst=2)
check("两次看门狗复位 → 复位环",
      [f.kind for f in sj.judge_window(_loop, SPEC)], ["reset_loop"])
# ★ 本档案是常驻模式，ignore_codes 是空 → 深睡复位算故障（A5 那个 bug 的形态）
_sleep = ok(0, "rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (X)\nx\n"
               "rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (X)", n_rst=2)
check("常驻档案下深睡复位 → 仍判故障",
      bool(sj.judge_window(_sleep, SPEC)), True)
check("busy 窗口不出致命结论",
      sj.judge_window(sj.observe({"拒绝原因": "串口已被占用"}, idx=0, phase="steady",
                                 requested_s=60, wall_s=60), SPEC), [])

# ══════════════════════════════════════════ 跨窗口

print("\n跨窗口 · 周期性缺席")
_good = [healthy(i) for i in range(20)]
_f, _r = sj.judge_run(_good, SPEC)
check("全健康 → 无致命", [f for f in _f if f.level == "fatal"], [])
check("每条 periodic 都通过",
      all(x.verdict == "pass" for x in _r if x.name in
          ("supervisor 心跳", "传感器采样", "电池采样")), True)

# supervisor 从第 12 窗起不再出现（60s 窗 × 阈值 90s → 需要 2 个连续静默窗）
_stop = _good[:12] + [ok(i, "\n".join([SOIL, BAT] * 2)) for i in range(12, 20)]
_f2, _r2 = sj.judge_run(_stop, SPEC)
_sil = [f for f in _f2 if f.kind == "silence" and "supervisor" in f.title]
check("supervisor 停了 → 致命", bool(_sil), True)
check("指出首个静默窗口", _sil[0].window, 12)
check("其它 periodic 不受影响",
      [x.verdict for x in _r2 if x.name == "传感器采样"], ["pass"])

# ★ 同样的数据但窗口都被截断 → 必须是「未能判定」而不是「通过」
_trunc = [sj.observe({"输出": "…（已省略前 99 字符）\ncut\n" + "\n".join([SOIL, BAT] * 2),
                      "行数": 5, "客观统计": {"复位标记出现次数": 0}},
                     idx=i, phase="steady", requested_s=60, wall_s=60)
          for i in range(20)]
_f3, _r3 = sj.judge_run(_trunc, SPEC)
check("全截断时 supervisor 不报致命",
      [f for f in _f3 if f.kind == "silence" and "supervisor" in f.title], [])
check("全截断时结论是「未能判定」",
      [x.verdict for x in _r3 if x.name == "supervisor 心跳"], ["undecided"])

# ★ 不可判窗口必须【打断】静默段，既不延长也不跨越。
# 宁可漏报不误报 —— 漏掉的那部分由 line_rate 那条兜底。
# 构造：supervisor 停了，但中间夹着不可判窗口，
# 使得任何一个【连续可判】段都攒不够 90s 静默。
_broken = []
for i in range(20):
    if i < 6:
        _broken.append(healthy(i))
    elif i % 2 == 0:                    # 偶数窗：没有 supervisor，但可判
        _broken.append(ok(i, "\n".join([SOIL, BAT] * 2)))
    else:                               # 奇数窗：不可判（端口缺席），打断静默段
        _broken.append(sj.observe({"拒绝原因": "检测不到开发板"}, idx=i,
                                  phase="steady", requested_s=60, wall_s=60))
_fb, _rb = sj.judge_run(_broken, SPEC)
check("不可判窗口打断静默段 → 不报 supervisor 停了",
      [f for f in _fb if f.kind == "silence" and "supervisor" in f.title], [])

print("\n跨窗口 · 趋势")
_leak = [healthy(i, heap=182000 - i * 800) for i in range(20)]   # -48000/h，净落差 11200
_f4, _r4 = sj.judge_run(_leak, SPEC)
_tr = [f for f in _f4 if f.kind == "trend"]
check("持续下降 → 趋势告警", bool(_tr), True)
check("趋势是 watch 不是 fatal", {f.level for f in _tr}, {"watch"})
check("告警里带理由（来自 soak.yaml 的 why）",
      "泄漏" in _tr[0].evidence.get("理由", ""), True)

# ★ 斜率超标、但首尾净落差不够 → 不告警。
# 两条【同时】成立才触发是有意的：斜率对端点敏感，净落差对中段形状不敏感。
# 真泄漏两条都满足；一次缓慢起伏只满足一条。
_shallow = [healthy(i, heap=182000 - i * 400) for i in range(20)]   # -24000/h 但净落差 5600
_fs, _ = sj.judge_run(_shallow, SPEC)
check("斜率超标但净落差不够 → 不告警", [f for f in _fs if f.kind == "trend"], [])

# ★ 抖动但不下降 —— 手写而不是随机，确定可复现
_jit = [healthy(i, heap=182000 + (1200 if i % 2 else -1200)) for i in range(20)]
_f5, _ = sj.judge_run(_jit, SPEC)
check("抖动不告警", [f for f in _f5 if f.kind == "trend"], [])

_few = [healthy(i) for i in range(5)]
_f6, _r6 = sj.judge_run(_few, SPEC)
check("样本不足 → 未能判定而不是通过",
      [x.verdict for x in _r6 if x.name == "空闲堆"], ["undecided"])

# 「通过」必须带余量数字，否则报告等于没写
check("通过也报数字与余量",
      all("余量" in x.detail for x in _r4 if x.name == "sensor 栈余量"), True)

print("\n跨窗口 · 端口缺席")
_absent = [healthy(i) for i in range(5)] + [
    sj.observe({"拒绝原因": "检测不到开发板"}, idx=i, phase="steady",
               requested_s=60, wall_s=60) for i in (5, 6)]
_f7, _ = sj.judge_run(_absent, SPEC)
check("常驻档案下端口消失 → 致命",
      [f.kind for f in _f7 if f.kind == "port"], ["port"])

# ★ 两种缺席语义别混：
#   未声明容忍 → 板子本来就不该消失，【任何】缺席都是故障
#   声明了容忍 → 深睡是设计的一部分，只有【连续】缺席超阈值才算死了
import dataclasses                                # noqa: E402
_TOL = dataclasses.replace(SPEC, tolerate_port_absent=True, max_absent_s=180)
_one = [healthy(i) for i in range(5)] + [
    sj.observe({"拒绝原因": "检测不到开发板"}, idx=5, phase="steady",
               requested_s=60, wall_s=60)] + [healthy(i) for i in range(6, 12)]
check("容忍档案下单个缺席窗口 → 不致命",
      [f for f in sj.judge_run(_one, _TOL)[0] if f.kind == "port"], [])
_many = [healthy(i) for i in range(3)] + [
    sj.observe({"拒绝原因": "检测不到开发板"}, idx=i, phase="steady",
               requested_s=60, wall_s=60) for i in (3, 4, 5, 6)]
check("容忍档案下连续缺席超阈值 → 致命",
      bool([f for f in sj.judge_run(_many, _TOL)[0] if f.kind == "port"]), True)

# ★ 趋势的时间轴用【计划时长】而不是实测 wall_s：
# 实测值在假 MCP 下接近 0，x 轴一塌缩，Theil–Sen 的分母变成微秒级，
# 斜率会炸成 1e16/小时 —— 第一版就是这样，而且它还「通过」了
_fastclock = [sj.observe(
    {"输出": healthy(i, heap=182000 - i * 1200).body, "行数": 16,
     "客观统计": {"复位标记出现次数": 0}},
    idx=i, phase="steady", requested_s=60, wall_s=0.001) for i in range(14)]
_ff, _fr = sj.judge_run(_fastclock, SPEC)
# 断言要看【数值】而不是格式：斜率是用 :.0f 印的，永远不会出现 "e+"，
# 按字符串判等于没验 —— 变异测试当场抓到了这一点
import re as _re                                  # noqa: E402
_heap = [r for r in _fr if r.name == "空闲堆"][0]
_slope = float(_re.search(r"([-+]?\d+)/小时", _heap.detail).group(1))
check("实测耗时接近 0 时斜率仍在合理量级（不炸）", abs(_slope) < 1e6, True)
check("斜率与按计划时长算出来的一致（-1200/窗 × 60 窗/小时）",
      abs(_slope + 72000) < 1, True)

# ★ line_rate 的分母必须是【实测】秒数（它就是「每秒多少行」），
# 但窗口太短时这个比值没有意义 —— 0.001s 里 16 行 = 16000 行/秒，
# 是个纯粹的假数。这种窗口要跳过，结论落在「样本不足」而不是「通过」。
_rate = [r for r in _fr if r.name == "输出行速率"][0]
check("超短窗口不进 line_rate（结论是样本不足而不是通过）",
      _rate.verdict, "undecided")

print("\n★ 纯函数：连调两次结果完全相同")
_a = sj.judge_run(_leak, SPEC)
_b = sj.judge_run(_leak, SPEC)
check("findings 相同", [(f.kind, f.title) for f in _a[0]], [(f.kind, f.title) for f in _b[0]])
check("rules 相同", [(r.name, r.verdict) for r in _a[1]], [(r.name, r.verdict) for r in _b[1]])

fakes.done()
