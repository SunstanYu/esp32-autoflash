"""RAG 检索层的单元测试 —— 不加载 embedding 模型，秒级。

只测能纯逻辑测的部分：目录行识别、关键词抽取、混合打分。
检索质量本身由 eval/run_rag_eval.py 用真语料量化（要加载模型，几秒）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docs_rag

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


print("① 目录行识别（上游剔除，不然检索全命中目录）")
check("典型目录行", docs_rag._is_toc_line("6.5.2 GPIO Matrix 233"), True)
check("多级目录行", docs_rag._is_toc_line("2.3.10.1 Interrupt Matrix 88"), True)
check("正文不是目录行",
      docs_rag._is_toc_line("6.5.2 GPIO Matrix routes signals to pads."), False)
check("纯标题不是目录行", docs_rag._is_toc_line("GPIO Matrix"), False)
check("空行不是目录行", docs_rag._is_toc_line("   "), False)

print("② 关键词抽取")
kws = docs_rag._keywords("How to configure a GPIO pin as output register")
check("过滤掉 configure/register 这类满篇都是的词",
      "register" in kws or "configure" in kws, False)
check("保留有判别力的词", "gpio" in kws, True)
check("保留 output", "output" in kws, True)
check("过滤停用词 the/a/to", any(w in kws for w in ("the", "a", "to")), False)
check("寄存器名整体保留",
      "gpio_pinn_int_type" in docs_rag._keywords("GPIO_PINn_INT_TYPE"), True)

print("③ 关键词打分用【子串】——这是克 PDF 粘连词的关键")
# TRM 里 23% 的块有这毛病："Interrupttypeselection"、"GPIOinterruptdisabl"
glued = [{"text": "GPIO_PINn_INT_TYPE Interrupttypeselection. 0: GPIOinterruptdisabled"}]
sc = docs_rag._kw_scores(glued, ["interrupt", "type"])
check("粘连词里也能命中（子串匹配）", float(sc[0]), 1.0)
check("没命中就是 0", float(docs_rag._kw_scores(glued, ["i2c", "spi"])[0]), 0.0)
check("部分命中按比例",
      round(float(docs_rag._kw_scores(glued, ["interrupt", "i2c"])[0]), 2), 0.5)
check("空关键词不炸", float(docs_rag._kw_scores(glued, [])[0]), 0.0)

print("④ 混合权重")
check("两个权重加起来是 1",
      round(docs_rag.VEC_WEIGHT + docs_rag.KW_WEIGHT, 6), 1.0)
check("语义仍是主项", docs_rag.VEC_WEIGHT > docs_rag.KW_WEIGHT, True)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
