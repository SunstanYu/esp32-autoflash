"""Embedding 选型 + 分块大小的消融实验。

    .venv/bin/python eval/run_embed_ablation.py            # 四格全跑
    .venv/bin/python eval/run_embed_ablation.py --only base m3

【为什么做这个】
2026-10-02 查出三件事，根因都是「选型时没看模型规格」：
  ① query 是中文、语料是英文，而 all-MiniLM-L6-v2 几乎没见过中英对照
     实测同一意思：中文 top1 0.285（全是无关块）vs 英文 0.527（全对）
  ② 模型 max_seq_length = 256 token，而块中位 349 token → **66% 被截断**
     含目标串的块里，有的目标在第 393 token —— 向量从没「看见」过
  ③ MAX_CHARS=1500 是凭感觉拍的，它其实被 ①② 绑死

【四格设计】每格都重建索引、重算向量，跑三套题。

  base   MiniLM(384d/256tok)  + 1500 字符   ← 现状
  chunk  MiniLM               + 1000 字符   ← 单独看「截断」的影响
  m3     bge-m3(1024d/8192tok)+ 1500 字符   ← 单独看「模型」的影响
  both   bge-m3               + 1000 字符   ← 上限

【三套题】
  tuned    18 道调参集 —— 权重就是在它上面扫出来的
  holdout  15 道，主题零重叠 —— 真正的推广性
  zh       把 tuned 的问题翻成中文 —— 直接量跨语言差距

⚠️ 每格都是【重新建索引 + 重新编码 2154 块】，bge-m3 慢，全跑约 20-30 分钟。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GRIDS = {
    "base":  ("sentence-transformers/all-MiniLM-L6-v2", 1500),
    "chunk": ("sentence-transformers/all-MiniLM-L6-v2", 1000),
    "m3":    ("BAAI/bge-m3", 1500),
    "both":  ("BAAI/bge-m3", 1000),
}

# tuned 集的中文版 —— 同一个意思，换语言。顺序与 rag_corpus.CASES 一致。
ZH = {
    "gpio-output": "怎么把 GPIO 配置成输出并设置电平",
    "gpio-interrupt": "GPIO 中断触发类型配置寄存器",
    "wdt-timer": "定时器组看门狗配置寄存器",
    "brownout": "欠压检测复位阈值",
    "strapping": "Strapping 引脚与启动模式选择",
    "usb-serial-jtag": "USB 串口 JTAG 控制器 CDC-ACM",
    "usb-otg": "USB OTG 全速外设",
    "i2c-timing": "I2C 时钟低电平周期时序配置",
    "spi-flash": "SPI flash 存储控制器寄存器",
    "ledc-pwm": "LEDC PWM 占空比配置",
    "rmt": "RMT 外设红外与 WS2812 信号生成",
    "temp-sensor": "片上温度传感器测量范围与精度",
    "interrupt-matrix": "中断矩阵外设中断源映射",
    "psram": "八线 PSRAM 配置与时序",
    "xtal32k": "32 kHz 晶振配置",
    "twai": "TWAI CAN 总线位定时配置",
    "mcpwm": "MCPWM 死区生成配置",
    "cache": "指令缓存与数据缓存配置",
}


def run_grid(name: str, model: str, max_chars: int) -> dict:
    """在子配置下重建索引并跑三套题。靠环境变量 + 重新 import 实现隔离。"""
    os.environ["ESP_EMBED_MODEL"] = model
    os.environ["ESP_MAX_CHARS"] = str(max_chars)
    for m in ("docs_rag", "eval.rag_corpus", "eval.rag_holdout", "eval.run_rag_eval"):
        if m in sys.modules:
            del sys.modules[m]
    import docs_rag                                       # noqa: E402
    from eval.rag_corpus import CASES                     # noqa: E402
    from eval.rag_holdout import CASES as HOLD            # noqa: E402
    from eval.run_rag_eval import first_hit_rank          # noqa: E402

    t0 = time.time()
    stats = docs_rag.build_index(force=not docs_rag._index_json().exists())
    chunks, vecs = docs_rag._load()
    build_s = time.time() - t0

    # 实测这套配置下有多少块超模型上限
    tok = docs_rag._model.tokenizer
    lim = docs_rag._model.max_seq_length
    sample = chunks[:400]
    ns = [len(tok.tokenize(c["text"])) for c in sample]
    over = sum(1 for n in ns if n > lim)

    out = {"格": name, "模型": model, "MAX_CHARS": max_chars,
           "块数": len(chunks), "维度": int(vecs.shape[1]),
           "模型上限token": lim,
           "超限比例": f"{over}/{len(sample)} = {over/len(sample)*100:.0f}%",
           "建索引秒": round(build_s, 1)}

    def score(cases, qmap=None):
        ranks = []
        for c in cases:
            q = (qmap or {}).get(c.id, c.query)
            ranks.append(first_hit_rank(docs_rag.search(q, k=5), c.must))
        n = len(ranks)
        return {"n": n,
                "Hit@1": sum(1 for r in ranks if r == 1),
                "Hit@3": sum(1 for r in ranks if r and r <= 3),
                "MRR": round(sum(1 / r if r else 0 for r in ranks) / n, 3)}

    t0 = time.time()
    out["tuned"] = score(CASES)
    out["holdout"] = score(HOLD)
    out["zh"] = score(CASES, ZH)
    out["检索秒"] = round(time.time() - t0, 1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", choices=list(GRIDS))
    a = ap.parse_args()
    grids = a.only or list(GRIDS)

    rows = []
    for g in grids:
        model, mc = GRIDS[g]
        print(f"\n{'='*66}\n▶ {g}：{model.rsplit('/',1)[-1]} + MAX_CHARS={mc}")
        r = run_grid(g, model, mc)
        rows.append(r)
        print(f"  块数 {r['块数']}  维度 {r['维度']}  模型上限 {r['模型上限token']} token"
              f"  超限 {r['超限比例']}  建索引 {r['建索引秒']}s")
        for k in ("tuned", "holdout", "zh"):
            s = r[k]
            print(f"    {k:8s} Hit@1 {s['Hit@1']:2d}/{s['n']:<2d} "
                  f"Hit@3 {s['Hit@3']:2d}/{s['n']:<2d} MRR {s['MRR']}")

    print(f"\n{'='*66}\n  汇总（Hit@1）")
    print(f"  {'格':6s} {'模型':16s} {'块':5s} {'超限':10s} "
          f"{'tuned':8s} {'holdout':9s} {'中文':8s}")
    for r in rows:
        print(f"  {r['格']:6s} {r['模型'].rsplit('/',1)[-1][:16]:16s} "
              f"{r['块数']:<5d} {r['超限比例'].split('=')[-1].strip():10s} "
              f"{r['tuned']['Hit@1']}/{r['tuned']['n']:<6d} "
              f"{r['holdout']['Hit@1']}/{r['holdout']['n']:<7d} "
              f"{r['zh']['Hit@1']}/{r['zh']['n']}")

    p = ROOT / "eval" / "results" / f"ablation-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
