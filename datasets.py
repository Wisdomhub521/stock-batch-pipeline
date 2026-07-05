# -*- coding: utf-8 -*-
"""
datasets.py — 数据集注册表：一个数据集 = 一段配置 + 一个prompt + 一个专属质检函数
想新增数据集（比如"定向发行"），只在这个文件里照葫芦画瓢加一节，主程序零改动。
（这个"注册表"结构借鉴自生产方案REFACTOR_SPEC的"纵向切片"设计——加一类数据不动主干。）
"""

from core import num, to_date, infer_board                           # 复用地基层的解析工具与板块识别

# ============================================================
# 数据集一：分红权息（从"权益分派实施公告"抽）
# ============================================================

DIVIDEND_PROMPT = """你是金融数据加工员。从下面的分红公告原文中抽取字段，只输出一个JSON对象，不要任何解释、不要markdown围栏。
字段与口径（抽不到就填null，禁止编造；金额一律换算为"元"输出纯数字）：
- sec_code: 证券代码，6位字符串
- sec_name: 证券简称
- plan_desc: 分配方案的原文表述（照抄一句）
- per10_bonus: 每10股送股数（原文若按"每股"表述，乘10换算）
- per10_cap: 每10股转增数（同上换算）
- per10_cash_pretax: 每10股派现金额，元，含税（原文若按"每股"表述，乘10换算）
- base_shares: 分红基数股本，股（可能扣除回购股，取公告口径）
- total_cash: 现金分红总额，元
- record_date: 股权登记日，格式YYYY-MM-DD
- ex_date: 除权除息日，格式YYYY-MM-DD
- pay_date: 现金红利发放日，格式YYYY-MM-DD
- source_note: 原文用的是"每股"还是"每10股"口径

公告原文：
"""


def qc_dividend(r):
    """分红专属规则（通用GX系列已在上游跑过，这里只管业务逻辑）。"""
    issues = []                                                      # (规则ID, 级别, 说明)

    # DV-02 送/转/派非负：负的送股派现物理上不存在（GX-02只管"能不能转成数字"，符号是业务规则，归这里管）
    for field in ("per10_bonus", "per10_cap", "per10_cash_pretax"):  # 三个每10股字段
        v = num(r.get(field))                                        # 解析
        if v is not None and v < 0:                                  # 能解析但为负
            issues.append(("DV-02", "block", f"{field} 为负数：{v}"))

    # DV-03 送转极端值：每10股送+转>30罕见，提请复核
    bonus, cap = num(r.get("per10_bonus")) or 0, num(r.get("per10_cap")) or 0  # 空按0
    if bonus + cap > 30:
        issues.append(("DV-03", "warn", f"每10股送转合计{bonus + cap}，极端值需复核"))

    # DV-04 日期铁律：登记日 < 除权除息日 ≤ 派息日
    rec, ex, pay = to_date(r.get("record_date")), to_date(r.get("ex_date")), to_date(r.get("pay_date"))  # 解析三个日期
    if rec and ex and not rec < ex:                                  # 登记日必须严格在前
        issues.append(("DV-04", "block", f"股权登记日{rec} 未早于 除权除息日{ex}"))
    if ex and pay and not ex <= pay:                                 # 派息不能早于除息
        issues.append(("DV-04", "block", f"除权除息日{ex} 晚于 派息日{pay}"))

    # DV-08 勾稽：总额 ≈ 每10股派现/10 × 基数股本（±1%）
    cash10, base, total = num(r.get("per10_cash_pretax")), num(r.get("base_shares")), num(r.get("total_cash"))  # 三个量
    if cash10 is not None and base is not None and total is not None:  # 三者齐备才勾稽
        expect = cash10 / 10 * base                                  # 理论总额
        if abs(expect - total) / max(total, 1) > 0.01:               # 相对偏差>1%
            issues.append(("DV-08", "warn",
                           f"勾稽不符：应为{expect:,.0f}元，公告{total:,.0f}元（十倍级偏差常因每股/每10股口径混淆）"))
    else:                                                            # 缺任一 → 跳过，但必须留痕（练习1教训：skip不许无声）
        missing = [f for f in ("per10_cash_pretax", "base_shares", "total_cash") if num(r.get(f)) is None]  # 找出缺谁
        issues.append(("DV-08", "info", f"勾稽跳过：{','.join(missing)} 缺失或不可解析"))

    # DV-01 口径提示：原文是"每股"表述时提醒确认已×10
    desc = str(r.get("plan_desc") or "") + str(r.get("source_note") or "")  # 两处一起查
    if "每股" in desc and "每10股" not in desc:
        issues.append(("DV-01", "warn", "原文为'每股'口径，确认per10字段已×10换算"))

    return issues


# ============================================================
# 数据集二：财务摘要（从"年度报告摘要"的主要会计数据表抽）
# 为什么抽摘要不抽正文：摘要仅约7-10页且法定含"主要会计数据"和"前十名股东"两节，
# 一份PDF同时喂财务和股东两个数据集——选对源文档比优化定位算法更省力（实测茅台摘要7页）。
# ============================================================

FINANCIAL_PROMPT = """你是金融数据加工员。下面是年度报告摘要中"主要会计数据和财务指标"相关内容，抽取字段，只输出一个JSON对象，不要解释、不要围栏。
注意：表格含近3年数据时，只取最新一期（本报告期）的数。金额一律换算为"元"输出纯数字；百分比输出数字不带%号。抽不到填null，禁止编造。
- sec_code: 证券代码，6位字符串
- sec_name: 证券简称
- report_date: 报告期末，格式YYYY-MM-DD（年报为该年12-31）
- revenue: 营业收入，元
- revenue_yoy: 营业收入同比增减，%
- net_profit: 归属于上市公司股东的净利润，元
- net_profit_yoy: 归母净利润同比增减，%
- deducted_net_profit: 扣除非经常性损益的净利润，元
- eps_basic: 基本每股收益，元/股
- roe_weighted: 加权平均净资产收益率，%
- total_assets: 总资产，元
- equity: 归属于上市公司股东的净资产，元
- ocf: 经营活动产生的现金流量净额，元

原文：
"""


def qc_financial(r):
    """财务摘要专属规则。"""
    issues = []

    # FN-01 营业收入非负：负营收物理上不存在（净利润可以负，营收不行）
    rev = num(r.get("revenue"))                                      # 解析营收
    if rev is not None and rev < 0:
        issues.append(("FN-01", "block", f"营业收入为负：{rev:,.0f}"))

    # FN-02 总资产必须为正
    ta = num(r.get("total_assets"))                                  # 解析总资产
    if ta is not None and ta <= 0:
        issues.append(("FN-02", "block", f"总资产非正：{ta:,.0f}"))

    # FN-03 结构约束：归母净资产 ≤ 总资产（资产=负债+权益，权益不可能超过资产）——BS-01勾稽思想的摘要版
    eq = num(r.get("equity"))                                        # 解析归母净资产
    if eq is not None and ta is not None and eq > ta * 1.001:        # 留0.1%容差吃四舍五入
        issues.append(("FN-03", "block", f"归母净资产{eq:,.0f} 大于 总资产{ta:,.0f}，必有一错"))

    # FN-04 ROE数量级：|ROE|>100% 极罕见，多半是单位错（比如把0.155抄成15.5又乘了100）
    roe = num(r.get("roe_weighted"))                                 # 解析ROE
    if roe is not None and abs(roe) > 100:
        issues.append(("FN-04", "warn", f"加权ROE={roe}%，数量级可疑，复核单位"))

    # FN-05 亏损留痕：归母净利为负不是错，但值得info一笔（下游看扣非/审计意见时有用）
    np_ = num(r.get("net_profit"))                                   # 解析归母净利润
    if np_ is not None and np_ < 0:
        issues.append(("FN-05", "info", f"归母净利润为负（{np_:,.0f}），亏损公司，留痕"))

    # FN-06【新三板口径】季报非强制：新三板公司出现Q1/Q3报告期不是错，但值得确认披露口径
    board, _ = infer_board(r.get("sec_code") or "")                  # 按代码识别板块
    d = to_date(r.get("report_date"))                                # 报告期
    if board == "新三板" and d and (d.month, d.day) in ((3, 31), (9, 30)):  # 新三板 + 季报期
        issues.append(("FN-06", "info", "新三板季报非强制披露，确认该数据的披露口径【待核：现行股转信披规则】"))

    # FN-07【规则库UN-03数量级反推】市值做锚：总资产/总市值落在离谱区间=单位几乎必错
    # 注意这是"机会型规则"：锚数据(mkt_cap)只有Wind源才有，缺锚时静默跳过是设计而非缺陷——
    # 与DV-08那种"核心勾稽必须留痕"不同：DV-08的三个输入是本数据集必备字段，缺=异常；mkt_cap是外挂锚，缺=常态
    mc = num(r.get("mkt_cap"))                                       # 总市值（元），Wind源附带
    if mc and ta:                                                    # 两个量都在才反推
        ratio = ta / mc                                              # 总资产/总市值
        if ratio > 1000 or ratio < 0.001:                            # 银行也就资产≈市值的10-20倍，超千倍=单位错（万元当元/亿当万）
            issues.append(("FN-07", "warn", f"总资产/总市值={ratio:,.1f}，数量级离谱，单位疑错（万元/元、亿/万混淆是头号嫌疑）"))

    return issues


# ============================================================
# 数据集三：十大股东（同样从"年度报告摘要"抽——和财务共用一份PDF）
# ============================================================

SHAREHOLDER_PROMPT = """你是金融数据加工员。下面是年度报告摘要中"前十名股东"相关内容，抽取字段，只输出一个JSON对象，不要解释、不要围栏。
数量一律为"股"的纯数字；比例输出数字不带%号。抽不到填null，禁止编造。
- sec_code: 证券代码，6位字符串
- sec_name: 证券简称
- report_date: 报告期末，格式YYYY-MM-DD
- total_shares: 总股本，股（若摘要中有）
- holders: 数组，每个元素是一个股东对象：
  - rank: 名次，整数
  - name: 股东名称（照抄原文）
  - qty: 持股数量，股
  - pct: 持股比例，%
  - nature: 股东性质（如 国有法人/境内自然人/其他，原文没有就null）
  - pledge: 质押或冻结情况（原文没有就null）

原文：
"""


def qc_shareholder(r):
    """十大股东专属规则。holders是嵌套列表，通用GX-02够不到里面，所以本函数自带成员级检查。"""
    issues = []
    holders = r.get("holders") or []                                 # 股东列表，兜空

    # SH-A 列表非空：股东数据集抽不到人=整体失败
    if not holders:
        issues.append(("SH-A", "block", "holders 为空，未抽到任何股东"))
        return issues                                                # 后面都依赖列表，直接返回

    # SH-B 成员级字段合法：qty/pct可解析、pct∈[0,100]（对应规则库SH-01）
    for h in holders:                                                # 逐个股东
        q, p = num(h.get("qty")), num(h.get("pct"))                  # 解析数量和比例
        tag = f"第{h.get('rank','?')}名 {h.get('name','?')}"          # 报警里标识是谁
        if q is None:
            issues.append(("SH-B", "block", f"{tag}：持股数量不可解析：{h.get('qty')!r}"))
        if p is None:
            issues.append(("SH-B", "block", f"{tag}：持股比例不可解析：{h.get('pct')!r}"))
        elif not 0 <= p <= 100:
            issues.append(("SH-B", "block", f"{tag}：持股比例越界：{p}"))

    # SH-C 合计约束：十大合计≤100（+0.5容差吃四舍五入）；过低则可疑（对应规则库SH-02）
    pcts = [num(h.get("pct")) for h in holders if num(h.get("pct")) is not None]  # 收集可解析的比例
    if pcts:
        s = sum(pcts)                                                # 求和
        if s > 100.5:
            issues.append(("SH-C", "block", f"十大股东比例合计{s:.2f}%超100，必有错"))
        elif s < 10:
            issues.append(("SH-C", "warn", f"十大合计仅{s:.2f}%，异常偏低，疑抽取不全"))

    # SH-D 排名连续且按持股降序（对应规则库SH-04）
    ranks = [h.get("rank") for h in holders]                         # 名次序列
    if ranks != list(range(1, len(holders) + 1)):                    # 应恰好是1..N
        issues.append(("SH-D", "warn", f"排名不连续或乱序：{ranks}"))
    qtys = [num(h.get("qty")) for h in holders]                      # 数量序列
    clean_q = [q for q in qtys if q is not None]                     # 只看可解析的
    if clean_q != sorted(clean_q, reverse=True):                     # 应当降序
        issues.append(("SH-D", "warn", "持股数量未按降序排列"))

    # SH-E 核心勾稽：pct ≈ qty/总股本×100（对应规则库SH-03；容差放宽到±0.5pp——LLM抽取+公告四舍五入）
    total = num(r.get("total_shares"))                               # 总股本
    if total:                                                        # 有总股本才能勾稽
        for h in holders:
            q, p = num(h.get("qty")), num(h.get("pct"))
            if q is not None and p is not None and abs(q / total * 100 - p) > 0.5:  # 偏差超0.5个百分点
                issues.append(("SH-E", "warn",
                               f"第{h.get('rank')}名 {h.get('name')}：按{q:,.0f}/{total:,.0f}应为{q/total*100:.2f}%，公告{p}%"))
    else:                                                            # 没有总股本：勾稽跳过要留痕（不许无声）
        issues.append(("SH-E", "info", "勾稽跳过：total_shares 缺失或不可解析"))

    return issues


# ============================================================
# 注册表：主程序只认这张表。新增数据集=加一个条目。
# ============================================================

DATASETS = {
    "dividend": {                                                    # 数据集标识（命令行 --datasets 用它）
        "name_cn": "分红权息",                                        # 中文名（报告里显示）
        "searchkeys": ("权益分派", "利润分配", "分红派息"),           # 标题检索词，逐个试（各家措辞不同：茅台用前者，比亚迪用中者）
        "title_include": ("实施",),                                   # 只要"实施公告"——预案/方案公告还没有登记日除息日，抽了也是null
        "title_exclude": ("取消", "更正", "H股"),                      # 排除取消/更正/H股公告（更正公告字段不全，v2先不碰）
        "pdf_keywords": ["每10股", "每股", "股权登记日", "除权除息", "派发现金", "现金红利"],  # 定位关键词
        "top_k": 4,                                                  # 取分数最高的4页
        "prompt": DIVIDEND_PROMPT,                                   # 抽取prompt
        "required_fields": ("sec_code", "sec_name", "record_date", "ex_date"),  # GX-01必填清单
        "numeric_fields": ("per10_bonus", "per10_cap", "per10_cash_pretax",     # GX-02可解析清单——
                           "base_shares", "total_cash"),                        #   base_shares/total_cash补进来了（练习1修复）
        "qc": qc_dividend,                                           # 专属质检函数
        "csv_fields": ("sec_code", "sec_name", "plan_desc", "per10_bonus", "per10_cap",  # CSV导出列顺序
                       "per10_cash_pretax", "base_shares", "total_cash",
                       "record_date", "ex_date", "pay_date", "source_note"),
    },
    "financial": {
        "name_cn": "财务摘要",
        "searchkeys": ("年度报告摘要",),                              # 直接检索摘要标题
        "title_include": ("年度报告摘要",),                            # 只要摘要（7-10页，含财务+股东两节）
        "title_exclude": ("英文", "取消"),                             # 排除英文版等
        "pdf_keywords": ["主要会计数据", "归属于上市公司股东的净利润", "营业收入",
                         "加权平均净资产收益率", "基本每股收益"],        # 实测：茅台摘要第4页得5分，其余页0分
        "top_k": 3,                                                  # 财务表通常1-2页，取3页保险
        "prompt": FINANCIAL_PROMPT,
        "required_fields": ("sec_code", "sec_name", "report_date", "revenue"),
        "numeric_fields": ("revenue", "revenue_yoy", "net_profit", "net_profit_yoy",
                           "deducted_net_profit", "eps_basic", "roe_weighted",
                           "total_assets", "equity", "ocf", "mkt_cap"),  # 全部数值字段都在GX-02覆盖下（mkt_cap为Wind源附带的锚）
        "qc": qc_financial,
        "csv_fields": ("sec_code", "sec_name", "report_date", "revenue", "revenue_yoy",
                       "net_profit", "net_profit_yoy", "deducted_net_profit",
                       "eps_basic", "roe_weighted", "total_assets", "equity", "ocf"),
    },
    "shareholder": {
        "name_cn": "十大股东",
        "searchkeys": ("年度报告摘要",),                              # 同样从年报摘要拿——与financial共用PDF（缓存自动生效）
        "title_include": ("年度报告摘要",),
        "title_exclude": ("英文", "取消"),
        "pdf_keywords": ["前十名股东", "前10名股东", "持股比例", "股东总数", "质押"],  # 实测：茅台摘要第5页得8分
        "top_k": 3,
        "prompt": SHAREHOLDER_PROMPT,
        "required_fields": ("sec_code", "sec_name", "report_date"),
        "numeric_fields": ("total_shares",),                          # 嵌套的holders由SH-B在数据集内部查
        "qc": qc_shareholder,
        "csv_fields": None,                                          # 股东是"一行一个股东"的特殊展开，主程序单独处理
    },
}

# ============================================================
# 演示数据：每个数据集配了干净/埋错记录，--demo 用它验证质检和汇总
# ============================================================

DEMO_RECORDS = {
    "dividend": [
        {  # 记录1：全对（应PASS）
            "sec_code": "100001", "sec_name": "演示股份A",
            "plan_desc": "每10股派发现金红利5.00元（含税）",
            "per10_bonus": 0, "per10_cap": 0, "per10_cash_pretax": 5.0,
            "base_shares": 100000000, "total_cash": 50000000,        # 勾稽相符：5/10×1亿=5000万 ✓
            "record_date": "2024-06-05", "ex_date": "2024-06-06", "pay_date": "2024-06-12",
            "source_note": "每10股",
        },
        {  # 记录2：埋4个错（v1同款：简称空/送股负/日期反/每股口径没换算）
            "sec_code": "100002", "sec_name": None,                   # 错1 → GX-01
            "plan_desc": "每股派发现金红利0.5元（含税）",               # 口径原文 → DV-01提示
            "per10_bonus": -1, "per10_cap": 0,                        # 错2 → DV-02送股为负
            "per10_cash_pretax": 0.5,                                 # 错3：没×10（真实每10股应为5元）
            "base_shares": 100000000, "total_cash": 50000000,         # → DV-08勾稽抓出10倍偏差
            "record_date": "2024-06-06", "ex_date": "2024-06-05",     # 错4 → DV-04日期反
            "pay_date": "2024-06-12", "source_note": "每股",
        },
        {  # 记录3：练习1专场——唯一的错就是 base_shares 写成中文
            "sec_code": "100003", "sec_name": "演示股份C",
            "plan_desc": "每10股派发现金红利5.00元（含税）",
            "per10_bonus": 0, "per10_cap": 0, "per10_cash_pretax": 5.0,
            "base_shares": "一亿股",                                   # v1漏网的那颗子弹 → 现在GX-02 block + DV-08 info留痕
            "total_cash": 50000000,
            "record_date": "2024-06-05", "ex_date": "2024-06-06", "pay_date": "2024-06-12",
            "source_note": "每10股",
        },
    ],
    "financial": [
        {  # 记录1：自洽（应PASS）
            "sec_code": "100001", "sec_name": "演示股份A", "report_date": "2025-12-31",
            "revenue": 1500000000, "revenue_yoy": 12.3,
            "net_profit": 200000000, "net_profit_yoy": 8.8, "deducted_net_profit": 190000000,
            "eps_basic": 0.45, "roe_weighted": 9.6,
            "total_assets": 5000000000, "equity": 3000000000, "ocf": 260000000,  # 净资产<总资产 ✓
        },
        {  # 记录2：埋3个错
            "sec_code": "100002", "sec_name": "演示股份B", "report_date": "2025-12-31",
            "revenue": "12.5亿",                                       # 错1：带中文单位 → GX-02（练习1修复在财务集同样生效）
            "revenue_yoy": 5.0,
            "net_profit": -30000000, "net_profit_yoy": -180.0,         # 亏损 → FN-05 info留痕（不是错）
            "deducted_net_profit": -35000000,
            "eps_basic": -0.07, "roe_weighted": 150.0,                 # 错2：ROE=150% → FN-04 warn
            "total_assets": 5000000000, "equity": 6000000000,          # 错3：净资产>总资产 → FN-03 block
            "ocf": 10000000,
        },
    ],
    "shareholder": [
        {  # 一条埋错记录：合计超100 / 排名跳号 / 非降序 / 勾稽偏差
            "sec_code": "100002", "sec_name": "演示股份B", "report_date": "2025-12-31",
            "total_shares": 1000000000,                                # 总股本10亿股
            "holders": [
                {"rank": 1, "name": "甲控股集团", "qty": 300000000, "pct": 30.0, "nature": "国有法人", "pledge": None},  # 自洽：3亿/10亿=30% ✓
                {"rank": 2, "name": "乙投资合伙", "qty": 200000000, "pct": 25.0, "nature": "其他", "pledge": None},       # 勾稽偏差：应为20% → SH-E
                {"rank": 4, "name": "丙自然人",   "qty": 150000000, "pct": 15.0, "nature": "境内自然人", "pledge": "质押"},# 跳号：没有第3名 → SH-D
                {"rank": 5, "name": "丁资管计划", "qty": 500000000, "pct": 40.0, "nature": "其他", "pledge": None},       # 非降序+把合计顶到110% → SH-D/SH-C
            ],
        },
    ],
}


# ============================================================
# 数据集四：行情质检（quote）—— 新三板规则的主场，仅Wind源
# 为什么单列：涨跌幅、无成交识别这些"最新三板"的规则都长在行情上；
# 而行情不走公告PDF——由Wind直接给结构化数据，跳过定位和LLM抽取，直进质检。
# ============================================================

def qc_quote(r):
    """行情专属规则。核心思想（知识库3.2）：质检阈值必须带"板块"维度参数化——
    拿沪深±10%去卡新三板会满屏假阳性，反过来新三板的-50/+100放到主板就是漏网。"""
    issues = []
    board, prof = infer_board(r.get("sec_code") or "")               # 识别板块，拿到该板块的涨跌幅档案

    vol, amt = num(r.get("volume")), num(r.get("amount"))            # 成交量、成交额
    o, h, l, c = num(r.get("open")), num(r.get("high")), num(r.get("low")), num(r.get("close"))  # 四价
    pre = num(r.get("pre_close"))                                    # 前收盘

    # QT-03 无成交识别：新三板基础层大量股票长期零成交——"没交易"是市场常态，不是采集故障
    no_trade = not vol                                               # 量为0或None视作无成交
    if no_trade:
        issues.append(("QT-03", "info", "无成交（新三板常态）——区分'无交易'与'缺数据'，勿当采集故障报修"))
    if vol and not amt:                                              # 有量没额=自相矛盾
        issues.append(("QT-03", "block", f"成交量{vol:,.0f}但成交额缺失/为0，量额矛盾"))

    # QT-01 价格逻辑：有成交时四价必须为正且满足 high≥max(开收)≥min(开收)≥low
    if not no_trade:                                                 # 无成交日四价可能为空，跳过价格逻辑
        for name, v in (("open", o), ("high", h), ("low", l), ("close", c)):  # 逐个价字段
            if v is None or v <= 0:
                issues.append(("QT-01", "block", f"{name} 缺失或非正：{v}"))
        if None not in (o, h, l, c) and not (h >= max(o, c) and l <= min(o, c) and h >= l):  # 四价齐了才比大小
            issues.append(("QT-01", "block", f"价格逻辑违规：O{o}/H{h}/L{l}/C{c}（high须为最高、low须为最低）"))

    # QT-02 涨跌幅按板块卡限：越界第一嫌疑是"公司行动没识别"（除权除息日标尺重刻），第二才是数据错
    if prof and c and pre:                                           # 板块已识别且有收盘/前收
        pct = c / pre - 1                                            # 涨跌幅
        if board == "新三板" and (r.get("transfer_type") == "做市"):  # 做市转让不设涨跌幅
            issues.append(("QT-02", "info", "做市转让不设涨跌幅，本规则跳过"))
        elif prof["limit"] is None:                                  # 板块档案里没配限制（老三板【待核】）
            issues.append(("QT-02", "info", f"{board} 涨跌幅规则未核实，跳过并留痕【待核】"))
        else:
            lo, hi = prof["limit"]                                   # 该板块的(跌限, 涨限)——新三板是不对称的(-0.5, 1.0)
            if not (lo - 0.005 <= pct <= hi + 0.005):                # ±0.5pp容差吃四舍五入；ST收窄未处理（需简称历史表，生产版再接）
                issues.append(("QT-02", "block",
                               f"涨跌幅{pct:+.1%}超出{board}限制[{lo:+.0%},{hi:+.0%}]——"
                               f"先查公司行动（除权除息未识别是头号嫌疑），再查新股/无价格笼子情形，最后才疑数据错"))

    # QT-04 均价夹逼：成交均价=amount/volume 必须落在[low,high]内——手/股、元/千元的单位错在这条上无处遁形
    if vol and amt and h and l:                                      # 四个量齐备
        vwap = amt / vol                                             # 成交均价
        if not (l * 0.99 <= vwap <= h * 1.01):                       # ±1%容差
            issues.append(("QT-04", "warn",
                           f"均价{vwap:,.3f}不在[{l},{h}]内——若偏差约100倍，volume口径是'手'还是'股'搞混了【Wind口径待核】"))

    # QT-05 状态一致性：停牌却有成交=矛盾
    status = str(r.get("trade_status") or "")                        # 交易状态字段（Wind取回的枚举值【待核】）
    if "停牌" in status and vol:
        issues.append(("QT-05", "warn", f"状态为'{status}'却有成交量{vol:,.0f}，状态与行情矛盾"))

    return issues


DATASETS["quote"] = {                                                # 追加注册（开闭原则：不动已有条目）
    "name_cn": "行情质检",
    "wind_only": True,                                               # 仅Wind源：行情不走公告PDF链路
    "required_fields": ("sec_code", "trade_date"),                   # GX-01必填
    "numeric_fields": ("pre_close", "open", "high", "low", "close", "volume", "amount"),  # GX-02可解析清单
    "qc": qc_quote,
    "csv_fields": ("sec_code", "sec_name", "trade_date", "transfer_type", "pre_close",
                   "open", "high", "low", "close", "volume", "amount", "trade_status"),
}


# ============================================================
# 数据集五：证券档案（profile）—— 主数据质检，新三板组的看家活，仅Wind源
# 挂牌≠上市、分层是动态属性、主办券商是新三板特有字段——全是你知识库第十章的考点
# ============================================================

def qc_profile(r):
    """证券档案（主数据）专属规则。"""
    issues = []
    board, _ = infer_board(r.get("sec_code") or "")                  # 板块

    # PF-01 分层枚举：现行只有创新层/基础层——"精选层"2021年已整体平移为北交所，出现即历史数据串期
    layer = r.get("layer")                                           # 分层字段
    if board == "新三板" and layer and layer not in ("创新层", "基础层"):
        issues.append(("PF-01", "block", f"分层'{layer}'非法（现行仅创新层/基础层；'精选层'已于2021.11平移为北交所）"))
    if board not in ("新三板",) and layer:                            # 非新三板不该有分层值
        issues.append(("PF-01", "warn", f"{board}股票带分层值'{layer}'，疑板块串档"))

    # PF-02 转让方式枚举：新三板二选一
    tt = r.get("transfer_type")                                      # 转让方式
    if board == "新三板" and tt and tt not in ("集合竞价", "做市"):
        issues.append(("PF-02", "block", f"转让方式'{tt}'非法（新三板仅 集合竞价/做市）"))

    # PF-03 挂牌≠上市（口径课代表规则）：北交所公司先挂牌后上市，两个日期都有且挂牌≤上市；
    # 新三板挂牌公司是"非上市公众公司"，根本不该有上市日期
    ld, ipo = to_date(r.get("list_date")), to_date(r.get("ipo_date"))  # 挂牌日 / 上市日
    if board == "北交所" and ld and ipo and not ld <= ipo:
        issues.append(("PF-03", "block", f"挂牌日{ld} 晚于 上市日{ipo}——北交所公司必先挂牌后上市，日期倒挂"))
    if board == "新三板" and ipo:
        issues.append(("PF-03", "warn", f"新三板挂牌公司出现上市日期{ipo}——挂牌≠上市，字段疑串（或该公司已迁北交所，主体映射待查）"))

    # PF-04 主办券商：新三板特有的持续督导角色，为空值得盯一眼
    if board == "新三板" and not r.get("sponsor_broker"):
        issues.append(("PF-04", "warn", "主办券商为空（新三板公告必有该角色，疑取数不全）"))

    # PF-05 日期不穿越
    for f in ("list_date", "ipo_date", "delist_date"):               # 三个生命周期日期
        d = to_date(r.get(f))
        if r.get(f) and d is None:                                   # 有值但解析不了
            issues.append(("PF-05", "block", f"{f} 无法解析：{r.get(f)!r}"))

    return issues


DATASETS["profile"] = {                                              # 追加注册
    "name_cn": "证券档案",
    "wind_only": True,                                               # 仅Wind源
    "required_fields": ("sec_code", "sec_name"),                     # 主数据最低要求
    "numeric_fields": (),                                            # 本数据集无数值字段
    "qc": qc_profile,
    "csv_fields": ("sec_code", "sec_name", "layer", "transfer_type", "sponsor_broker",
                   "list_date", "ipo_date", "delist_date", "status"),
}


# ---- 新数据集的演示数据（追加，供--demo离线验证新规则）----

DEMO_RECORDS["quote"] = [
    {  # 记录1：新三板集合竞价 +85% —— 在沪深必错，在新三板完全合法（不对称限制的震撼教育）
        "sec_code": "430001", "sec_name": "演示新三板A", "trade_date": "2026-07-03",
        "transfer_type": "集合竞价", "pre_close": 10.0,
        "open": 10.5, "high": 18.5, "low": 10.2, "close": 18.5,      # +85%，落在[-50%,+100%]内 → PASS
        "volume": 52000, "amount": 780000, "trade_status": "交易",
    },
    {  # 记录2：沪主板 +25% → QT-02 block（越界，报警文案会教你先查公司行动）
        "sec_code": "600001", "sec_name": "演示沪主板B", "trade_date": "2026-07-03",
        "transfer_type": None, "pre_close": 10.0,
        "open": 10.1, "high": 12.6, "low": 10.0, "close": 12.5,      # +25% > 主板+10% → block
        "volume": 8000000, "amount": 92000000, "trade_status": "交易",
    },
    {  # 记录3：新三板做市股 +150% → QT-02 info跳过（做市不设涨跌幅）
        "sec_code": "830001", "sec_name": "演示做市C", "trade_date": "2026-07-03",
        "transfer_type": "做市", "pre_close": 4.0,
        "open": 4.1, "high": 10.0, "low": 4.0, "close": 10.0,        # +150%，做市不设限 → 仅info
        "volume": 12000, "amount": 90000, "trade_status": "交易",
    },
    {  # 记录4：基础层零成交 → QT-03 info（无交易≠缺数据）
        "sec_code": "870001", "sec_name": "演示基础层D", "trade_date": "2026-07-03",
        "transfer_type": "集合竞价", "pre_close": 6.0,
        "open": None, "high": None, "low": None, "close": None,      # 无成交日四价为空是常态
        "volume": 0, "amount": 0, "trade_status": "交易",
    },
    {  # 记录5：深主板"手/股"口径错 → QT-04 warn（均价夹逼抓单位错）
        "sec_code": "000101", "sec_name": "演示深主板E", "trade_date": "2026-07-03",
        "transfer_type": None, "pre_close": 10.0,
        "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,       # 价格正常
        "volume": 1000000, "amount": 101000, "trade_status": "交易", # 均价=0.101，偏离百倍 → 量的单位是"手"被当成"股"
    },
]

DEMO_RECORDS["profile"] = [
    {  # 记录1：北交所档案，挂牌早于上市 → PASS（先挂牌后上市的正确形态）
        "sec_code": "920001", "sec_name": "演示北交所F",
        "layer": None, "transfer_type": None, "sponsor_broker": None,
        "list_date": "2019-05-20", "ipo_date": "2024-04-08", "delist_date": None, "status": "上市",
    },
    {  # 记录2：新三板档案埋3个错——精选层已成历史/挂牌公司带上市日期/主办券商缺失
        "sec_code": "430009", "sec_name": "演示新三板G",
        "layer": "精选层",                                            # 错1 → PF-01 block（精选层2021年已平移为北交所）
        "transfer_type": "集合竞价", "sponsor_broker": None,           # 错3 → PF-04 warn
        "list_date": "2020-03-10", "ipo_date": "2022-06-01",          # 错2 → PF-03 warn（挂牌≠上市）
        "delist_date": None, "status": "挂牌",
    },
]
