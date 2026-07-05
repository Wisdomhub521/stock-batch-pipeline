# -*- coding: utf-8 -*-
"""
wind_source.py — Wind数据源适配层：用WindPy取数，产出与巨潮链路完全同构的记录字典 → 直接复用质检/汇总
仅在装有Wind金融终端且已登录的电脑上可用（公司工位）。WindPy不用pip装——终端自带（修复/安装插件见下）。

【第一天核对工作流 · 10分钟搞定所有待核字段】
1. 打开Wind终端 → 顶部搜"API"或走 量化 → API接口 → 代码生成器；
2. 函数选 wss（截面）/ wsd（时序）/ wset（报表集），在左侧字段树勾选你要的指标；
3. 生成Python代码，把里面的真实字段助记符对照本文件的 FIELD_MAPS 逐个替换；
4. 本文件所有【待核】标注处，就是需要你核对的全部位置——字段名集中在FIELD_MAPS一处，改完全局生效。

【合规红线 · 上岗第一周先问清】
Wind数据受服务合同约束：能否把Wind取出的数据发给外部LLM（DeepSeek）做摘要/加工，
必须先确认公司内部口径【待核】。本项目在 --source wind 且 --summary 同开时会强制弹确认。
"""

from datetime import datetime                                        # 处理Wind返回的日期对象

from core import to_wind_code                                        # 6位代码 → 带后缀Wind代码 + 板块名

_w = None                                                            # WindPy连接句柄（模块级缓存，整个批次只start一次）


# ============================================================
# 字段名集中营：核对后只改这里，别去改各fetch函数
# 值为None的字段=助记符未确认，fetch会返回None并由质检以info/warn留痕
# ============================================================

FIELD_MAPS = {
    "quote": {                                                       # wsd 日行情字段（这组是Wind最通用字段，确定度：中-高）
        "pre_close": "pre_close",                                    # 前收盘价
        "open": "open", "high": "high", "low": "low", "close": "close",  # 四价
        "volume": "volume",                                          # 成交量——单位是"股"还是"手"【待核】，QT-04均价夹逼规则会替你抓出口径错
        "amount": "amt",                                             # 成交额（元）
        "trade_status": "trade_status",                              # 交易状态（枚举值如"交易/停牌"【待核】）
    },
    "financial": {                                                   # wss + rptDate 年报截面（助记符确定度：中，逐个过代码生成器）
        "revenue": "oper_rev",                                       # 营业收入【待核】
        "revenue_yoy": "yoy_or",                                     # 营收同比%【待核】
        "net_profit": "np_belongto_parcomshareholder",               # 归母净利润【待核】
        "net_profit_yoy": "yoynetprofit",                            # 归母净利同比%【待核】
        "deducted_net_profit": "deductedprofit",                     # 扣非净利润【待核】
        "eps_basic": "eps_basic",                                    # 基本每股收益【待核】
        "roe_weighted": "roe_avg",                                   # 加权ROE%【待核】
        "total_assets": "tot_assets",                                # 总资产【待核】
        "equity": "eqy_belongto_parcomshareholder",                  # 归母净资产【待核】
        "ocf": "net_cash_flows_oper_act",                            # 经营现金流净额【待核】
        "mkt_cap": "mkt_cap_ard",                                    # 总市值（FN-07数量级锚用）【待核】
    },
    "dividend": {                                                    # wss 分红字段（Wind权息口径较绕：年度/预案/实施，务必用代码生成器核对）
        "per10_cash_pretax": None,                                   # 每10股派现(税前)【待核：Wind常给"每股"口径如div_cashbeforetax2，取回后×10】
        "record_date": None,                                         # 股权登记日【待核】
        "ex_date": None,                                             # 除权除息日【待核】
        "pay_date": None,                                            # 派息日【待核】
    },
    "profile": {                                                     # 证券档案（新三板特色字段助记符我无法确认，全部待核）
        "list_date": "ipo_date",                                     # 【待核】注意口径陷阱：Wind的ipo_date对新三板挂牌公司返回什么？挂牌日和上市日是两个字段
        "layer": None,                                               # 新三板分层（创新层/基础层）【待核：可能在wset板块/概念接口】
        "transfer_type": None,                                       # 转让方式（集合竞价/做市）【待核】
        "sponsor_broker": None,                                      # 主办券商【待核】
        "delist_date": None,                                         # 摘牌/退市日【待核】
    },
}


# ============================================================
# 连接管理
# ============================================================

def ensure_available():
    """确认WindPy可用并已连接。失败时给出人话级指引而不是裸异常。"""
    global _w                                                        # 写模块级句柄
    if _w is not None:                                               # 已连过
        return _w
    try:
        from WindPy import w                                         # 延迟导入：没装Wind的机器上，本模块仍可被import（--demo不受影响）
    except ImportError:                                              # 没有WindPy
        raise SystemExit("未检测到WindPy：--source wind 只能在装有Wind金融终端的电脑运行。\n"
                         "安装方法：登录Wind终端 → 量化 → API接口 → 修复/安装Python插件（不是pip install）。")
    r = w.start()                                                    # 启动连接（首次会拉起终端登录态）
    if getattr(r, "ErrorCode", -1) != 0:                             # 非0=连接失败
        raise SystemExit(f"WindPy连接失败 ErrorCode={getattr(r, 'ErrorCode', '?')}：确认终端已登录、账号有API权限（部分套餐API是单独开通的【待核】）。")
    _w = w                                                           # 缓存句柄
    return _w


def _check(res, what):
    """统一检查Wind返回：ErrorCode非0直接抛，把错误码带出来（-40520007=无数据等，具体含义查官方错误码表）。"""
    if res.ErrorCode != 0:                                           # Wind的返回对象都带ErrorCode
        raise RuntimeError(f"Wind取数失败[{what}] ErrorCode={res.ErrorCode}（查Wind官方错误码表；常见：无权限/无数据/超日限额）")
    return res


def _wss_dict(wcode, field_map, options=""):
    """按field_map取一只股票的wss截面，返回{目标字段: 值}；助记符为None的字段直接置None。"""
    w = ensure_available()                                           # 拿句柄
    wanted = {k: v for k, v in field_map.items() if v}               # 只取已确认助记符的字段
    out = {k: None for k in field_map}                               # 先全置None（未确认的保持None，让质检留痕）
    if not wanted:                                                   # 一个能取的都没有
        return out
    res = _check(w.wss(wcode, ",".join(wanted.values()), options), f"wss:{wcode}")  # 一次请求取全部字段
    for (target, _), values in zip(wanted.items(), res.Data):        # res.Data与字段顺序一一对应，每项是[值]列表
        v = values[0] if values else None                            # 单代码取第0个
        out[target] = _norm(v)                                       # 规范化（日期转字符串、NaN留给core.num处理）
    return out


def _norm(v):
    """Wind值规范化：datetime → 'YYYY-MM-DD' 字符串；其余原样（NaN由core.num统一识别为缺失）。"""
    if isinstance(v, datetime):                                      # Wind日期字段常回datetime
        return v.strftime("%Y-%m-%d")                                # 统一成本项目的日期字符串口径
    return v


def _latest_annual_rpt():
    """自动推最近一个'应已披露'的年报报告期：5月起用上年1231（年报法定4-30披露完），1-4月用前年1231。"""
    today = datetime.now()                                           # 当前日期
    year = today.year - 1 if today.month >= 5 else today.year - 2    # 5月为界
    return f"{year}1231"                                             # Wind的rptDate格式YYYYMMDD


# ============================================================
# 各数据集的取数函数：产出与巨潮链路同构的记录字典
# ============================================================

def fetch(code, ds_key, rpt=None):
    """统一入口：按数据集分发。返回记录dict（字段名与datasets.py的qc/csv完全对齐）。"""
    dispatch = {"quote": _fetch_quote, "financial": _fetch_financial,  # 数据集 → 取数函数
                "shareholder": _fetch_shareholder, "dividend": _fetch_dividend,
                "profile": _fetch_profile}
    if ds_key not in dispatch:                                       # 理论到不了（注册表校验过），防御一下
        raise ValueError(f"wind源不认识数据集：{ds_key}")
    return dispatch[ds_key](code, rpt)                               # 执行


def _fetch_quote(code, rpt=None):
    """最近一个交易日的日行情。用wsd取近5天再取最后一行，避开节假日判断。"""
    w = ensure_available()
    wcode, board = to_wind_code(code)                                # 拼Wind代码，顺带拿板块
    fm = FIELD_MAPS["quote"]                                         # 行情字段表
    res = _check(w.wsd(wcode, ",".join(fm.values()), "ED-5D", "",    # 近5个交易日到今天（ED-5D=EndDate往前5天）
                       ""), f"wsd:{wcode}")
    rec = {"sec_code": code, "sec_name": None, "trade_date": None,   # 记录骨架（sec_name行情接口不带，档案集有）
           "transfer_type": None, "board": board}                    # 转让方式【待核字段】暂None：QT-02对新三板默认按集合竞价卡限并留痕
    if res.Times:                                                    # 有返回的时间轴
        rec["trade_date"] = _norm(res.Times[-1] if not isinstance(res.Times[-1], str) else datetime.strptime(res.Times[-1], "%Y-%m-%d"))  # 最后一个交易日
    for (target, _), series in zip(fm.items(), res.Data):            # 每个字段一条时序
        rec[target] = _norm(series[-1]) if series else None          # 取最后一天的值
    return rec


def _fetch_financial(code, rpt=None):
    """指定报告期（默认最近应披露年报）的财务摘要截面。"""
    wcode, _ = to_wind_code(code)
    rpt = rpt or _latest_annual_rpt()                                # 报告期
    rec = _wss_dict(wcode, FIELD_MAPS["financial"], f"rptDate={rpt};rptType=1")  # rptType=1合并报表【参数名待核】
    name = _wss_dict(wcode, {"sec_name": "sec_name"})                # 证券简称单独补一枪（sec_name是Wind通用字段，确定度高）
    rec.update({"sec_code": code, "sec_name": name.get("sec_name"),
                "report_date": f"{rpt[:4]}-{rpt[4:6]}-{rpt[6:]}"})   # 报告期转本项目口径YYYY-MM-DD
    return rec


def _fetch_shareholder(code, rpt=None):
    """指定报告期的前十大股东。walk: wset报表集——报表名与参数名【待核·代码生成器里选"十大股东"生成】。"""
    w = ensure_available()
    wcode, _ = to_wind_code(code)
    rpt = rpt or _latest_annual_rpt()
    res = _check(w.wset("top10shareholders", f"windcode={wcode};rdate={rpt}"),  # 报表名top10shareholders【待核】
                 f"wset:top10:{wcode}")
    cols = {f: i for i, f in enumerate(res.Fields)}                  # 字段名→列号（防御式：不同版本列序可能不同）
    holders = []                                                     # 收集股东
    n = len(res.Data[0]) if res.Data else 0                          # 行数
    for i in range(n):                                               # 逐行（每行一个股东）
        def col(name):                                               # 按字段名安全取值（缺列返回None）
            j = cols.get(name)                                       # 列号
            return _norm(res.Data[j][i]) if j is not None else None
        holders.append({"rank": i + 1,                               # 名次按返回顺序编（Wind按持股降序返回【待核】）
                        "name": col("holder_name"),                  # 股东名称【字段名待核】
                        "qty": col("holder_quantity"),               # 持股数量【待核】
                        "pct": col("holder_pct"),                    # 持股比例%【待核】
                        "nature": col("holder_nature"),              # 股东性质【待核】
                        "pledge": None})                             # 质押状态wset未必带【待核】
    name = _wss_dict(wcode, {"sec_name": "sec_name", "total_shares": "total_shares"})  # 简称+总股本（total_shares助记符【待核】，SH-E勾稽的分母）
    return {"sec_code": code, "sec_name": name.get("sec_name"),
            "report_date": f"{rpt[:4]}-{rpt[4:6]}-{rpt[6:]}",
            "total_shares": name.get("total_shares"), "holders": holders}


def _fetch_dividend(code, rpt=None):
    """最近年度分红。Wind权息字段口径最绕（年度/预案/实施、每股/每10股），FIELD_MAPS里全部待核——
    核对前本函数返回骨架记录，质检会以GX-01/DV-08留痕提示字段缺失，这是设计好的'未完成但诚实'状态。"""
    wcode, _ = to_wind_code(code)
    rec = _wss_dict(wcode, FIELD_MAPS["dividend"], f"year={(rpt or _latest_annual_rpt())[:4]}")  # year参数【待核】
    name = _wss_dict(wcode, {"sec_name": "sec_name"})                # 简称
    if rec.get("per10_cash_pretax") is not None:                     # 若核对后接的是"每股"口径字段
        pass                                                         # 【待核后处理】Wind若返回每股值，此处 ×10 —— 别忘了DV-01盯的就是这个口径
    rec.update({"sec_code": code, "sec_name": name.get("sec_name"),
                "plan_desc": None, "per10_bonus": None, "per10_cap": None,  # 送转字段待核后补
                "base_shares": None, "total_cash": None, "source_note": "Wind字段（口径待核）"})
    return rec


def _fetch_profile(code, rpt=None):
    """证券档案（主数据）。新三板特色字段（分层/转让方式/主办券商）助记符全部待核——
    当前先取通用字段，缺的由PF规则以warn/info留痕，正好形成你的'待补字段清单'。"""
    wcode, board = to_wind_code(code)
    fm = dict(FIELD_MAPS["profile"])                                 # 复制档案字段表
    fm["sec_name"] = "sec_name"                                      # 补上高确定度的简称字段
    rec = _wss_dict(wcode, fm)                                       # 一次取
    rec.update({"sec_code": code, "board": board,
                "ipo_date": None if board == "新三板" else rec.get("list_date"),  # 【待核】临时口径：新三板不该有上市日；挂牌/上市字段区分等核对后重写
                "status": None})                                     # 证券状态【待核】
    return rec
