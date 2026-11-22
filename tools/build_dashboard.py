#!/usr/bin/env python3
"""从 runs/*.json 抽出看板数据。

【为什么要抽，不直接把原文件喂给页面】
runs/ 里有几 KB 级的大块：串口全文（str(1254) 起）、查文档命中的 PDF
原文摘录（单条就有 8KB）。99 份全量内联进单页是几 MB，而页面上真正要看的
是【结构】——谁在第几轮选了什么动作、判定的哪一项红了、实际改了哪几行。
全文只在点开某一轮时才需要，那时再去读原文件。

【成本覆盖率必须显式带出来】
成本埋点是 257b780 之后才加的，99 份里只有 42 份有 cost 段。
在 42 份上算平均然后当成 99 份的结论是【假数据】——所以 has_cost 逐份标注，
页面上成本类统计只在 has_cost 的子集上算，且把 42/99 摆在顶部。

【soak-* 是另一个工具的产物】
顶层字段是 argv/spec/wall_s/findings/shape，和闭环的 run 记录没有共同结构。
不丢弃（它们是真实历史），但 schema 标成 "soak"，绝不混进任何闭环统计。
"""
import ast
import json
import os
import re
import sys
import glob
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS_DIR = os.path.join(ROOT, "runs")

# 串口/文档全文的保留长度。只为了让页面能显示个开头判断"是不是我要找的那轮"，
# 不是为了阅读 —— 要读全文就去开原文件。
PREVIEW_CHARS = 400

# 家族前缀 → 显示名。顺序有意义：先匹配长前缀，否则 cmp-base- 会被 cmp- 抢走。
FAMILIES = [
    ("cmp-base-", "cmp-base"),
    ("cmp-haiku-", "cmp-haiku"),
    ("as7343-bringup", "as7343-bringup"),
    ("eval-", "eval"),
    ("soak-", "soak"),
    ("starved-tasks", "starved-tasks"),
    ("a8-tasks", "a8-tasks"),
    ("cost-", "cost"),
    ("cmp-", "cmp-其他"),
]


def family_of(run_id):
    for prefix, name in FAMILIES:
        if run_id.startswith(prefix):
            return name
    return "其他"


def clip(s, n=PREVIEW_CHARS):
    """截断字符串，并把被截掉多少显式告诉页面 —— 页面不该假装自己看到了全文。"""
    if not isinstance(s, str):
        return None
    if len(s) <= n:
        return {"text": s, "clipped": 0}
    return {"text": s[:n], "clipped": len(s) - n}


# 查文档摘要里每条命中的头部形如：[1] 来源 esp32-s3_trm.pdf（相关度 0.35）
HIT_RE = re.compile(r"\[(\d+)\]\s*来源\s*(\S+?)（相关度\s*([\d.]+)）")


def slim_docs(d):
    """剥掉 RAG 命中的 PDF 原文，只留来源和相关度。

    原文留着没用 —— 页面上要判断的是"这次检索有没有找对东西"，
    而那由【来源文件名 + 相关度 + 疑似没有】三者就能判断。
    实测 as7343-bringup-01 两次查文档最高分 0.35/0.45，命中全是
    esp32-s3_trm.pdf 的 SPI/UART 寄存器章节，和 AS7343 毫无关系。
    这种空转要在页面上一眼看见，而不是埋在 8KB 文本里。
    """
    if not isinstance(d, dict):
        return None
    hits = [
        {"idx": int(i), "source": src, "score": float(sc)}
        for i, src, sc in HIT_RE.findall(d.get("摘要") or "")
    ]
    return {
        "hit_count": d.get("命中数"),
        "top_score": d.get("最高分"),
        "suspect_miss": d.get("疑似没有"),
        "query": clip(d.get("查询")),
        "retrieval_query": clip(d.get("检索用查询"), 200),
        "variants": len(d.get("检索变体") or []),
        "hits": hits,
        "summary_chars": len(d.get("摘要") or ""),   # 原文多长，提示"点开要读多少"
    }


def slim_fix(f):
    """保留每处改动的文件名和新旧片段 —— 这是「实际做了什么」。

    memory.py 的 docstring 记过：模型说要改代码而一个字都没动，是个重要信号。
    所以 edits 为空和没有 fix 字段必须能区分，不能都显示成"没改"。
    """
    if not isinstance(f, dict):
        return None
    edits = []
    for e in (f.get("edits") or []):
        if not isinstance(e, dict):
            continue
        edits.append({
            "file": e.get("file"),
            "old": clip(e.get("old"), 200),
            "new": clip(e.get("new"), 200),
        })
    return {
        "edits": edits,
        "edit_count": len(edits),
        "note": clip(f.get("说明"), 200),
        "infra_fail": f.get("基础设施失败") or "",
    }


def slim_review(r):
    if not isinstance(r, dict):
        return None
    return {
        "agreed": r.get("同意"),
        "issues": [clip(x, 300) for x in (r.get("问题") or []) if isinstance(x, str)],
        "note": clip(r.get("说明"), 300),
    }


def slim_round(r):
    if not isinstance(r, dict):
        return None
    out = {
        "round": r.get("round"),
        "compile": r.get("compile"),
        "flash": r.get("flash"),
        "verdict": r.get("verdict"),
        "reason": r.get("reason"),
        # checks 是判定的逐项结果，形如 {"①非空": true, "④数值范围": false}。
        # 原样保留 —— 它小，而且"哪一项红了"是页面最核心的信息之一。
        "checks": r.get("checks") if isinstance(r.get("checks"), dict) else None,
        "serial_lines": r.get("serial_lines"),
        "serial_truncated": r.get("serial_truncated"),
        "serial_preview": clip(r.get("serial")),
        "flash_fail": r.get("flash_fail"),
    }
    if isinstance(r.get("fix"), dict):
        out["fix"] = slim_fix(r["fix"])
    if isinstance(r.get("review"), dict):
        out["review"] = slim_review(r["review"])
    if isinstance(r.get("查文档"), dict):
        out["docs"] = slim_docs(r["查文档"])
    return out


def slim_decision(d):
    if not isinstance(d, dict):
        return None
    return {
        "round": d.get("round"),
        "action": d.get("action"),
        # why 保留【全文】：这是全套数据里最有价值的字段 —— 模型用自然语言
        # 解释"为什么选这个动作"。几百字，99 份加起来也不大，不值得截。
        "why": d.get("why"),
        "reason_seen": d.get("reason_seen"),
        "question": d.get("question") or "",
        "forensics": d.get("forensics") or [],
    }


def slim_cost(c):
    if not isinstance(c, dict):
        return None
    return {
        "total_usd": c.get("total_usd"),
        "calls": c.get("calls"),
        "tokens": c.get("tokens") or {},
        "by_site": c.get("by_site") or {},
        "by_stage": c.get("by_stage") or {},
        "by_model": c.get("by_model") or {},
        # 这三个是【数据质量位】，不是统计量：有值就说明这次记账本身不完整，
        # 页面上要单独标出来，而不是静默并进总额。
        "unreported_usd_calls": c.get("unreported_usd_calls"),
        "leaked_to_default": c.get("leaked_to_default"),
        "record_errors": c.get("record_errors"),
        "malformed_fields": c.get("malformed_fields"),
    }


def parse_topology():
    """从 graph.py 的 AST 里机械解析状态机拓扑。

    【为什么解析而不是手抄】手抄的框图会过期：以后往 build() 里加一个节点
    或改一条条件边，图不会跟着变，而页面上一张【看起来对】的错图
    比没有图更糟 —— 它不会报错。
    同样的道理 hardware/PINOUT.md 里写过：「从网表机械导出，不是手抄」。

    认三种调用：
        g.add_node("名字", fn)
        g.add_edge(A, B)                        （A/B 可能是 START/END 常量）
        g.add_conditional_edges(SRC, fn, {标签: 目标, ...})
    """
    src = os.path.join(ROOT, "graph.py")
    try:
        tree = ast.parse(open(src, encoding="utf-8").read())
    except Exception as e:
        return {"nodes": [], "edges": [], "error": f"{type(e).__name__}: {e}"}

    def lit(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            return n.value
        if isinstance(n, ast.Name):          # START / END 这类常量名
            return n.id
        return None

    nodes, edges = [], []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
            continue
        a = n.func.attr
        if a == "add_node" and n.args:
            v = lit(n.args[0])
            if v and v not in nodes:
                nodes.append(v)
        elif a == "add_edge" and len(n.args) >= 2:
            src_, dst = lit(n.args[0]), lit(n.args[1])
            if src_ and dst:
                edges.append({"from": src_, "to": dst, "label": None, "cond": False})
        elif a == "add_conditional_edges" and len(n.args) >= 3:
            src_ = lit(n.args[0])
            mapping = n.args[2]
            if src_ and isinstance(mapping, ast.Dict):
                for k, v in zip(mapping.keys, mapping.values):
                    kk, vv = lit(k), lit(v)
                    if kk and vv:
                        edges.append({"from": src_, "to": vv, "label": kk, "cond": True})
    return {"nodes": nodes, "edges": edges, "error": None}


def slim_trace(t):
    """trace 条目本来就小，原样留。

    action_why 可能几百字但【不截】—— 看板的卡片栈就是靠它说明
    「模型为什么选这一步」，截了卡片就只剩动作名。
    """
    if not isinstance(t, dict):
        return None
    return {k: v for k, v in t.items() if k in (
        "node", "t0", "dt", "verdict", "reason", "action", "action_why",
        "action_note", "outcome", "fix_round", "flash_fail", "infra_error",
        "board_offline")}


def load_all():
    rows, errors = [], []
    for path in sorted(glob.glob(os.path.join(RUNS_DIR, "*.json"))):
        base = os.path.basename(path)
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            errors.append({"file": base, "error": f"{type(e).__name__}: {e}"})
            continue

        run_id = d.get("run_id") or base[:-5]
        # soak 系没有 run_id/outcome/rounds，靠 argv/spec 认。
        is_soak = ("argv" in d) or ("spec" in d)

        row = {
            "run_id": run_id,
            "file": base,
            "family": family_of(run_id),
            "schema": "soak" if is_soak else "loop",
            # 顶层没有时间字段，mtime 是唯一的时间来源。
            # 它不可靠（复制文件会变），所以页面上标成"文件时间"而不是"运行时间"。
            "mtime": os.path.getmtime(path),
        }

        if is_soak:
            row.update({
                "outcome": None,
                "wall_s": d.get("wall_s"),
                "listened_s": d.get("listened_s"),
                "finding_count": len(d.get("findings") or []),
                "has_cost": False,
            })
            rows.append(row)
            continue

        cost = slim_cost(d.get("cost"))
        row.update({
            "outcome": d.get("outcome"),
            "fix_rounds": d.get("fix_rounds"),
            "elapsed_sec": d.get("elapsed_sec"),
            "final_message": clip(d.get("final_message"), 600),
            "model_map": d.get("model_map"),
            "has_error": bool(d.get("error_traceback")),
            "has_cost": cost is not None,
            "cost": cost,
            "rounds": [x for x in (slim_round(r) for r in (d.get("rounds") or [])) if x],
            "decisions": [x for x in (slim_decision(x) for x in (d.get("decisions") or [])) if x],
            "actions_taken": [a for a in (d.get("actions_taken") or []) if isinstance(a, str)],
            # 2026-11-22 之前的运行没有 trace 字段。has_trace 显式带出来，
            # 页面据此显示「这次运行没有路径记录」而不是画一条猜出来的路径。
            "trace": [x for x in (slim_trace(t) for t in (d.get("trace") or [])) if x],
        })
        row["has_trace"] = bool(row["trace"])
        rows.append(row)
    return rows, errors


def main():
    rows, errors = load_all()
    loop = [r for r in rows if r["schema"] == "loop"]
    costed = [r for r in loop if r["has_cost"]]

    traced = [r for r in loop if r.get("has_trace")]
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "runs": rows,
        "parse_errors": errors,
        "topology": parse_topology(),
        "coverage": {
            "total_files": len(rows),
            "loop_runs": len(loop),
            "soak_runs": len(rows) - len(loop),
            "with_cost": len(costed),
            "with_trace": len(traced),
        },
    }

    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, "dashboard_data.json")
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with open(out, "w", encoding="utf-8") as f:
        f.write(blob)

    # 内联进模板，产出自包含单页。
    #
    # 【为什么内联而不是 fetch('dashboard_data.json')】file:// 下 fetch 会被
    # CORS 拦掉，要么起个本地服务器、要么内联。起服务器就违背了"双击打开"。
    #
    # 【为什么必须转义 '<'】数据里有串口日志和代码片段，一旦出现 </script
    # 就会把宿主 script 标签提前闭合，整页白屏。\u003c 是合法的 JSON 转义，
    # JSON.parse 还原后一模一样，但 HTML 分词器看不到尖括号。
    tpl_path = os.path.join(here, "dashboard_template.html")
    html_out = os.path.join(ROOT, "dashboard.html")
    if os.path.exists(tpl_path):
        with open(tpl_path, encoding="utf-8") as f:
            tpl = f.read()
        if "__DATA__" not in tpl:
            print("警告：模板里没有 __DATA__ 占位符，没生成 dashboard.html")
        else:
            safe = blob.replace("<", "\\u003c")
            with open(html_out, "w", encoding="utf-8") as f:
                f.write(tpl.replace("__DATA__", safe))
            print(f"写入 {html_out}  ({os.path.getsize(html_out)/1024:.0f} KB)")
    else:
        print(f"警告：找不到模板 {tpl_path}")

    size = os.path.getsize(out)
    print(f"写入 {out}  ({size/1024:.0f} KB)")
    print(f"  文件总数     {len(rows)}")
    print(f"  闭环运行     {len(loop)}")
    print(f"  soak（排除）  {len(rows)-len(loop)}")
    print(f"  有成本数据   {len(costed)}/{len(loop)}  ← 成本统计只在这个子集上算")
    tp = payload["topology"]
    print(f"  有路径记录   {len(traced)}/{len(loop)}  ← 流程图回放只能用这个子集")
    print(f"  拓扑         {len(tp['nodes'])} 节点 / {len(tp['edges'])} 条边"
          + (f"  解析失败：{tp['error']}" if tp.get("error") else ""))
    if errors:
        print(f"  解析失败     {len(errors)}")
        for e in errors:
            print(f"    {e['file']}: {e['error']}")
    print(f"  决策条数     {sum(len(r.get('decisions') or []) for r in loop)}")
    print(f"  轮次条数     {sum(len(r.get('rounds') or []) for r in loop)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
