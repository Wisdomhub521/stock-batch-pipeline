# -*- coding: utf-8 -*-
"""
batch_pipeline.py — 批量主程序 v3：双数据源（巨潮/Wind）× 五数据集 → 质检 → 总报告 + CSV + 可选DeepSeek摘要

跑法速查：
  python batch_pipeline.py --demo                                    # 演示：五数据集内置数据→质检→总报告（不联网不要Key）
  python batch_pipeline.py --demo --summary                          # 演示+打印"摘要会发给模型的完整prompt"（不真调用）
  python batch_pipeline.py --list stocks.txt                         # 巨潮源：清单 × 分红/财务/股东
  python batch_pipeline.py --list stocks.txt --summary               # 同上 + 每股生成DeepSeek数据摘要
  python batch_pipeline.py --list neeq.txt --source wind             # Wind源：清单 × 全部五数据集（新三板/北交所走这条）
  python batch_pipeline.py 430047 --source wind --datasets quote     # 单只新三板股票行情质检
  python batch_pipeline.py --list stocks.txt --force                 # 无视已有结果强制重跑

断点续跑：results/json/{代码}_{数据集}.json 即进度标记；换数据源重跑同一任务请加 --force（结果文件不区分来源）。
"""

import argparse                      # 命令行参数
import csv                           # 导出CSV
import json                          # 读写结果JSON
import os                            # 路径与目录
import traceback                     # 失败时打印完整堆栈
from collections import Counter      # 统计规则命中次数
from datetime import datetime        # 报告时间戳

import core                          # 地基层：网络/爬取/定位/LLM/通用质检/板块识别
import wind_source                   # Wind适配层（WindPy是延迟导入的，没装Wind的机器import本行也不会炸）
import summarizer                    # DeepSeek摘要层
from core import JSON_DIR, OUT_DIR   # 结果目录常量
from datasets import DATASETS, DEMO_RECORDS  # 数据集注册表 + 演示数据


# ---------- 质检组装 ----------

def run_all_qc(record, ds, task_code):
    """一条记录的完整质检 = 通用GX系列 + 数据集专属规则。"""
    return core.run_generic_qc(record, ds, task_code) + ds["qc"](record)  # 两段拼接


def qc_status(issues):
    """由问题列表判定记录状态：有block=BLOCK，只有warn=WARN，只有info或全无=PASS。"""
    levels = {lv for _, lv, _ in issues}                             # 收集级别
    if "block" in levels:
        return "BLOCK"
    if "warn" in levels:
        return "WARN"
    return "PASS"                                                    # info不影响通过（报告里仍列出）


# ---------- 单任务处理（错误隔离：单任务失败不拖垮批次）----------

def process_task(code, ds_key, api_key, org_cache, force, source, rpt):
    """处理一个(股票, 数据集)任务。source决定走巨潮公告链路还是Wind直取链路，两条路汇合于同一个质检出口。"""
    ds = DATASETS[ds_key]                                            # 数据集配置
    task = {"code": code, "ds": ds_key, "ds_cn": ds["name_cn"],      # 结果骨架
            "status": "", "record": None, "issues": []}
    json_path = os.path.join(JSON_DIR, f"{code}_{ds_key}.json")      # 结果文件=进度标记
    try:
        if os.path.exists(json_path) and not force:                  # 断点续跑：已有结果直接复用
            with open(json_path, encoding="utf-8") as f:
                task["record"] = json.load(f)
            task["issues"] = run_all_qc(task["record"], ds, code)    # 复用时重新质检——数据不动，规则常新
            task["status"] = "完成·复用已有结果"
            return task

        if ds.get("wind_only") and source != "wind":                 # 行情/档案只有Wind有：巨潮源跑到它们要明确提示
            task["status"] = "仅支持 --source wind"
            return task

        if source == "wind":                                         # ===== Wind直取链路：结构化数据直进质检 =====
            record = wind_source.fetch(code, ds_key, rpt)            # 取数（内部已做ErrorCode检查）
            os.makedirs(JSON_DIR, exist_ok=True)                     # 落结果
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
            task["record"] = record
            task["issues"] = run_all_qc(record, ds, code)            # 与巨潮链路共用同一个质检出口
            task["status"] = "完成"
            return task

        # ===== 巨潮公告链路（原样保留）：爬取 → 定位 → LLM抽取 → 质检 =====
        board, prof = core.infer_board(code)                         # 先验板块：北交所/新三板别进巨潮链路白跑
        if prof is None or prof["cninfo"] is None:
            task["status"] = f"{board}不走巨潮，用 --source wind"
            return task

        if code not in org_cache:                                    # orgId进程内缓存
            org_cache[code] = core.get_org_id(code)
        ann = core.find_announcement(code, org_cache[code],          # 多searchkey候选池取全局最新
                                     ds["searchkeys"], ds["title_include"], ds["title_exclude"])
        if not ann:
            task["status"] = "无公告"
            return task
        pdf_path = core.download_pdf(ann, code)                      # 下载或命中缓存
        text = core.locate_text(pdf_path, ds["pdf_keywords"], ds["top_k"])  # 计分定位

        if not api_key:                                              # 没Key：止步定位并留原文
            os.makedirs(OUT_DIR, exist_ok=True)
            txt = os.path.join(OUT_DIR, f"{code}_{ds_key}_定位原文.txt")
            with open(txt, "w", encoding="utf-8") as f:
                f.write(text)
            task["status"] = "无Key·止步定位"
            return task

        raw = core.call_deepseek(text, api_key, ds["prompt"])        # LLM抽取（json_mode默认True）
        try:
            record = core.parse_llm_json(raw)                        # 解析JSON
        except (ValueError, json.JSONDecodeError):
            os.makedirs(OUT_DIR, exist_ok=True)
            bad = os.path.join(OUT_DIR, f"{code}_{ds_key}_解析失败原始输出.txt")  # dead letter落盘
            with open(bad, "w", encoding="utf-8") as f:
                f.write(raw)
            task["status"] = "解析失败(原始输出已存)"
            return task

        os.makedirs(JSON_DIR, exist_ok=True)                         # 保存抽取结果
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
        task["record"] = record
        task["issues"] = run_all_qc(record, ds, code)
        task["status"] = "完成"
        return task

    except Exception as e:                                           # 兜住一切：本任务失败，批次继续
        task["status"] = f"失败({type(e).__name__}: {e})"
        traceback.print_exc()
        return task


# ---------- 汇总报告 ----------

def build_summary(tasks):
    """全部任务 → 一份总报告字符串。"""
    lines = ["=" * 60,
             f"批次汇总报告  {datetime.now().strftime('%Y-%m-%d %H:%M')}",
             "=" * 60]
    status_cnt = Counter(t["status"].split("(")[0] for t in tasks)   # 状态计数
    lines.append("任务状态：" + "  ".join(f"{k}×{v}" for k, v in status_cnt.items()))

    done = [t for t in tasks if t["record"] is not None]             # 有记录的才谈质检
    qc_cnt = Counter(qc_status(t["issues"]) for t in done)
    lines.append(f"质检结论：PASS×{qc_cnt.get('PASS',0)}  WARN×{qc_cnt.get('WARN',0)}  BLOCK×{qc_cnt.get('BLOCK',0)}"
                 f"（block=不得入库，warn=入库打标）")

    rule_cnt = Counter(rid for t in done for rid, lv, _ in t["issues"] if lv in ("block", "warn"))  # info不计入排行
    if rule_cnt:
        lines.append("\n--- 规则命中排行（哪类错最多，就先修哪个环节）---")
        for rid, n in rule_cnt.most_common():
            lines.append(f"  {rid} ×{n}")

    lines.append("\n--- 任务明细 ---")
    lines.append(f"{'代码':<8}{'数据集':<8}{'状态':<22}{'质检':<7}问题数")
    for t in tasks:
        qc = qc_status(t["issues"]) if t["record"] is not None else "-"
        n_issue = sum(1 for _, lv, _ in t["issues"] if lv != "info")
        lines.append(f"{t['code']:<8}{t['ds_cn']:<8}{t['status']:<22}{qc:<7}{n_issue}")

    lines.append("\n--- 报警明细（含info留痕）---")
    any_issue = False
    for t in tasks:
        if t["issues"]:
            any_issue = True
            lines.append(f"\n[{t['code']} · {t['ds_cn']}]  质检={qc_status(t['issues'])}")
            for rid, lv, msg in t["issues"]:
                lines.append(f"    {rid}({lv}): {msg}")
    if not any_issue:
        lines.append("（无报警）")
    return "\n".join(lines)


def export_csv(tasks):
    """按数据集导出CSV（utf-8-sig，Excel直开不乱码）。"""
    by_ds = {}                                                       # 分桶
    for t in tasks:
        if t["record"] is not None:
            by_ds.setdefault(t["ds"], []).append(t)
    for ds_key, ts in by_ds.items():
        ds = DATASETS[ds_key]
        path = os.path.join(OUT_DIR, f"汇总_{ds_key}.csv")
        with open(path, "w", newline="", encoding="utf-8-sig") as f: # utf-8-sig：给Excel的BOM
            w = csv.writer(f)
            if ds_key == "shareholder":                              # 股东：长表展开，一行一个股东
                w.writerow(["sec_code", "sec_name", "report_date", "total_shares",
                            "rank", "name", "qty", "pct", "nature", "pledge", "质检"])
                for t in ts:
                    r = t["record"]
                    for h in (r.get("holders") or []):
                        w.writerow([r.get("sec_code"), r.get("sec_name"), r.get("report_date"),
                                    r.get("total_shares"), h.get("rank"), h.get("name"),
                                    h.get("qty"), h.get("pct"), h.get("nature"), h.get("pledge"),
                                    qc_status(t["issues"])])
            else:                                                    # 其余：宽表，一行一条记录
                fields = list(ds["csv_fields"])
                w.writerow(fields + ["质检"])
                for t in ts:
                    w.writerow([t["record"].get(f) for f in fields] + [qc_status(t["issues"])])
        print(f"[已导出] {path}")


def finish(tasks):
    """收尾三件套：打印总报告、存报告、导CSV。返回tasks供摘要阶段复用。"""
    report = build_summary(tasks)
    print("\n" + report)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "批次汇总报告.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"\n[已保存] {path}")
    export_csv(tasks)
    return tasks


# ---------- 摘要阶段 ----------

def run_summaries(tasks, api_key):
    """按股票分组生成DeepSeek数据摘要。单只失败不影响其他（错误隔离同款待遇）。"""
    by_code = {}                                                     # 代码 → 该股全部任务
    for t in tasks:
        if t["record"] is not None:                                  # 只有拿到数据的任务才进摘要
            by_code.setdefault(t["code"], []).append(t)
    if not by_code:
        print("[摘要] 无可用记录，跳过")
        return
    print(f"\n== 摘要阶段：{len(by_code)} 只股票 ==")
    for code, ts in by_code.items():                                 # 逐股
        try:
            path = summarizer.summarize_code(code, ts, api_key)      # 生成并落盘
            print(f"  [摘要完成] {path}")
        except Exception as e:                                       # 失败打印后继续下一只
            print(f"  [摘要失败] {code}: {type(e).__name__}: {e}")


def confirm_wind_llm_compliance():
    """合规闸门：Wind数据外发到DeepSeek前必须人工确认公司允许。默认拒绝。"""
    print("\n" + "!" * 60)
    print("合规确认：你即将把【Wind终端取得的数据】发送给外部LLM（DeepSeek）。")
    print("Wind数据受服务合同约束，能否外发/喂第三方模型以公司内部口径为准【待核】。")
    print("!" * 60)
    try:
        ans = input("确认公司政策允许此操作？(y/N) ")                  # 交互确认
    except EOFError:                                                 # 非交互环境（调度器里跑）拿不到输入
        ans = "n"                                                    # 默认拒绝——合规问题上宁可错杀
    return ans.strip().lower() == "y"                                # 只认明确的y


# ---------- 三种入口 ----------

def read_stock_list(path):
    """清单文件：一行一个代码，#后是注释，空行跳过。"""
    codes = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.split("#")[0].strip()
            if s:
                codes.append(s)
    return codes


def run_batch(codes, ds_keys, force, source, rpt, do_summary):
    """批量主循环：清单 × 数据集，处理后汇总，可选摘要。"""
    if source == "wind":                                             # Wind源先验环境：没终端就别开跑
        wind_source.ensure_available()
    api_key = core.load_deepseek_key()                               # DeepSeek Key（巨潮抽取和摘要要用；Wind直取不用）
    if source == "cninfo" and not api_key:
        print("[提示] 未配置DeepSeek Key：巨潮链路只做 爬取+定位（配Key后重跑续上）")
    if do_summary and not api_key:
        print("[提示] 未配置DeepSeek Key：--summary 将跳过")
        do_summary = False
    if do_summary and source == "wind" and not confirm_wind_llm_compliance():  # 合规闸门
        print("[摘要] 未获确认，已关闭（质检照常进行）")
        do_summary = False

    org_cache = {}                                                   # orgId缓存（仅巨潮链路用）
    tasks, total, i = [], len(codes) * len(ds_keys), 0
    for code in codes:
        for ds_key in ds_keys:
            i += 1
            print(f"\n[{i}/{total}] {code} · {DATASETS[ds_key]['name_cn']}（源：{source}）")
            t = process_task(code, ds_key, api_key, org_cache, force, source, rpt)
            print(f"    => {t['status']}")
            tasks.append(t)
    finish(tasks)
    if do_summary and api_key:                                       # 摘要放在质检之后：摘要要引用质检结论
        run_summaries(tasks, api_key)


def run_demo(do_summary):
    """演示模式：五个数据集的内置记录 → 质检 → 总报告；--summary时额外打印prompt预览（不调用模型）。"""
    print("== 演示模式：5个数据集的内置记录（含干净与埋错）→ 质检 → 总报告 ==")
    tasks = []
    for ds_key, records in DEMO_RECORDS.items():
        for r in records:
            tasks.append({"code": r.get("sec_code", "??????"),
                          "ds": ds_key, "ds_cn": DATASETS[ds_key]["name_cn"],
                          "status": "完成·演示", "record": r,
                          "issues": run_all_qc(r, DATASETS[ds_key], r.get("sec_code"))})
    finish(tasks)
    print("\n验证要点：quote记录1（新三板+85%）应PASS而记录2（沪主板+25%）应BLOCK——同一个涨跌幅，隔板块生死两重天；"
          "profile记录2应命中'精选层已成历史'与'挂牌≠上市'两课。")
    if do_summary:                                                   # 摘要预览：让你看清将要发给模型的原文
        code = "100002"                                              # 挑数据集最全的演示股票
        preview = summarizer.build_prompt_preview(code, [t for t in tasks if t["code"] == code])
        os.makedirs(summarizer.SUMMARY_DIR, exist_ok=True)
        p = os.path.join(summarizer.SUMMARY_DIR, "演示_prompt预览.txt")
        with open(p, "w", encoding="utf-8") as f:                    # 全文落盘
            f.write(preview)
        print(f"\n== 摘要prompt预览（前800字，全文见 {p}）==\n{preview[:800]}\n...")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="批量公告/终端数据管道 v3")
    parser.add_argument("code", nargs="?", default=None, help="单只股票代码（与--list二选一）")
    parser.add_argument("--list", dest="list_file", help="股票清单文件路径，如 stocks.txt")
    parser.add_argument("--datasets", default=None,
                        help="逗号分隔的数据集；缺省时巨潮源=dividend,financial,shareholder，wind源=全部五个")
    parser.add_argument("--source", choices=("cninfo", "wind"), default="cninfo",
                        help="数据源：cninfo=巨潮公告链路（沪深），wind=Wind终端直取（含新三板/北交所）")
    parser.add_argument("--rpt", default=None, help="报告期YYYYMMDD（wind源的财务/股东用），缺省自动取最近应披露年报")
    parser.add_argument("--summary", action="store_true", help="批次结束后用DeepSeek为每股生成数据摘要")
    parser.add_argument("--demo", action="store_true", help="演示模式（不联网不要Key）")
    parser.add_argument("--force", action="store_true", help="无视已有结果强制重跑")
    args = parser.parse_args()

    if args.demo:
        run_demo(args.summary)
    else:
        if args.datasets:                                            # 用户显式指定
            ds_keys = [s.strip() for s in args.datasets.split(",") if s.strip()]
        else:                                                        # 按源给默认：wind能吃全五，cninfo只吃走公告的三个
            ds_keys = list(DATASETS) if args.source == "wind" else ["dividend", "financial", "shareholder"]
        unknown = [k for k in ds_keys if k not in DATASETS]
        if unknown:
            raise SystemExit(f"未知数据集：{unknown}，可选：{list(DATASETS)}")
        if args.list_file:
            run_batch(read_stock_list(args.list_file), ds_keys, args.force, args.source, args.rpt, args.summary)
        elif args.code:
            run_batch([args.code], ds_keys, args.force, args.source, args.rpt, args.summary)
        else:
            parser.print_help()
