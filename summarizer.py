# -*- coding: utf-8 -*-
"""
summarizer.py — 用DeepSeek给每只股票生成"数据摘要"（类似研报开头的公司概览段）
设计立场：这是**数据的摘要，不是观点的研报**——只允许归纳输入里的数字，禁止引入外部知识。
数据岗写给客户/内部看的东西，最怕模型顺嘴编一句"行业领先"，所以反编造规则写死在prompt里。
"""

import json                          # 把记录打包成给模型看的输入
import os                            # 建目录、拼路径

import core                          # 复用call_deepseek（json_mode=False走散文输出）
from core import OUT_DIR             # 结果根目录
from datasets import DATASETS        # 拿数据集中文名

SUMMARY_DIR = os.path.join(OUT_DIR, "摘要")                           # 摘要输出目录

SUMMARY_PROMPT = """你是金融数据团队的助理。基于下面提供的结构化数据（且仅基于这些数据），为该公司写一份中文"数据摘要"，风格类似研报开头的公司数据概览，但必须遵守以下铁律：
1. 只允许使用输入中出现的数字与事实；输入里没有的信息一律不写或注明"未披露"。禁止引入任何外部知识——不得出现行业地位、竞争格局、市场空间、前景预测等无法从输入直接得出的表述。
2. 引用的数字必须与输入完全一致；可以做同比/占比/倍数等四则运算，但要写清计算口径（如"经营现金流/归母净利≈1.2倍"）。
3. 输入中每组数据都附带质检状态（qc_status）：BLOCK的数据不得引用（可写一句"某某数据未通过质检，暂不采用"）；WARN的数据引用时须括注"（该数据带质检警示）"。
4. 输出Markdown，结构固定为四节：## 一、经营业绩 ## 二、盈利质量 ## 三、股东与分红 ## 四、数据质量说明。每节2-4句，全文不超过450字。
5. 语气克制、平实、可核对，像数据口径文档，不像营销文案。第四节要把本次数据的warn/block情况和缺失字段如实写明。

输入数据（JSON）：
"""


def _pack_input(code, tasks):
    """把该股票的所有任务结果打包成喂给模型的JSON文本：记录 + 质检状态 + 报警摘要。"""
    from batch_pipeline import qc_status                             # 延迟导入避免循环依赖（batch也import本模块）
    payload = {"sec_code": code, "datasets": {}}                     # 输入骨架
    for t in tasks:                                                  # 逐任务
        if t["record"] is None:                                      # 没拿到记录的任务（无公告/失败）不进摘要输入
            continue
        payload["datasets"][DATASETS[t["ds"]]["name_cn"]] = {        # 用中文名做键，模型读着顺
            "qc_status": qc_status(t["issues"]),                     # PASS/WARN/BLOCK
            "qc_issues": [f"{rid}({lv}): {msg}" for rid, lv, msg in t["issues"]][:8],  # 报警列表（截前8条防超长）
            "data": t["record"],                                     # 记录本体
        }
    return json.dumps(payload, ensure_ascii=False, indent=1)         # 中文原样、轻缩进


def summarize_code(code, tasks, api_key):
    """为一只股票生成并保存摘要。返回摘要文件路径；失败抛异常（由调用方错误隔离）。"""
    text = _pack_input(code, tasks)                                  # 打包输入
    md = core.call_deepseek(text, api_key, SUMMARY_PROMPT,           # 复用统一的LLM通道（限速/截断检测/重试都继承）
                            json_mode=False,                         # 摘要要Markdown散文，必须关JSON模式
                            temperature=0.3)                         # 略高于抽取的0：给行文一点流畅度，数字仍受prompt铁律约束
    os.makedirs(SUMMARY_DIR, exist_ok=True)                          # 建目录
    path = os.path.join(SUMMARY_DIR, f"{code}_摘要.md")               # 一股一文件
    with open(path, "w", encoding="utf-8") as f:                     # utf-8落盘
        f.write(f"# {code} 数据摘要（自动生成，仅归纳输入数据）\n\n{md}\n")  # 加标题声明"仅归纳"性质
    return path


def build_prompt_preview(code, tasks):
    """演示模式用：只构造会发给模型的完整prompt并返回，不真正调用——让你看清模型到底收到什么。"""
    return SUMMARY_PROMPT + _pack_input(code, tasks)                 # prompt + 输入 = 实际请求体里的content
