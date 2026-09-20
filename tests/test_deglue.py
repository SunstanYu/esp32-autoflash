"""B7 拆粘连词的回归测试。"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import deglue

ok = fail = 0


def chk(name, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  ✅ {name}")
    else:
        fail += 1; print(f"  ❌ {name}\n     得到 {got!r}\n     期望 {want!r}")


print("deglue：")
# 一元语言模型必须选对，这三条是历史上踩过的坑
chk("Set this bit to enable（曾切成 Sett his bit toe nable）",
    deglue.deglue("SetthisbittoenableManualEncryption")[0],
    "Set this bit to enable Manual Encryption")
chk("Interrupt 不被切碎（曾切成 In ter rupt）",
    deglue.deglue("Interrupttypeselection")[0],
    "Interrupt type selection")
chk("寄存器名不许动",
    deglue.deglue("The SPI_MEM_CTRL register controls it")[0],
    "The SPI_MEM_CTRL register controls it")
chk("正常文本原样返回",
    deglue.deglue("This is already fine")[0], "This is already fine")
chk("没有粘连词时计数为 0",
    deglue.deglue("This is already fine")[1], 0)

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
