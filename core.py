# -*- coding: utf-8 -*-
"""
core.py — 地基层：网络请求、爬取、PDF定位、LLM调用、通用质检
这一层不关心"抽什么数据"，只提供所有数据集共用的机器。
（数据集的差异全部在 datasets.py；批量调度在 batch_pipeline.py）
"""

import json                          # 字典 <-> JSON 互转
import os                            # 环境变量、路径、建目录
import re                            # 正则：剥围栏、校验格式
import time                          # 限速用的 sleep 和时间戳
from datetime import datetime        # 日期字符串解析

import requests                      # HTTP 请求
import pdfplumber                    # PDF 文字提取

# ---------- 配置 ----------
HEADERS = {                                                          # 所有请求共用的HTTP头
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",  # 固定一个真实浏览器UA（合规：不做UA池）
    "Referer": "http://www.cninfo.com.cn",                           # 表明来自巨潮站内，缺了部分接口拒绝
}
MIN_INTERVAL = 1.0                   # 限速：请求间隔至少1秒（批量模式下这条更重要——量大了更不能失礼）
MAX_RETRY = 3                        # 网络失败最多重试次数
TIMEOUT = 20                         # 单请求超时秒数
PDF_DIR = "data/pdf"                 # PDF缓存目录
OUT_DIR = "results"                  # 结果根目录
JSON_DIR = os.path.join(OUT_DIR, "json")  # 每个(股票,数据集)的抽取结果JSON放这——它同时充当"断点续跑"的进度标记

# ---- DeepSeek 参数（换模型/调参只改这四行；依据 2026-07 官方文档 api-docs.deepseek.com）----
DEEPSEEK_MODEL = "deepseek-v4-flash"      # 模型名：官方2026-04-24上线；旧名deepseek-chat/deepseek-reasoner将于2026-07-24停用，别再用
DEEPSEEK_MAX_TOKENS = 32000               # 输出上限：官方最大384K；十大股东JSON实际约1-2K token，32K是十几倍安全余量（按实际生成量计费，上限大≠多花钱）
DEEPSEEK_TEMPERATURE = 0.0                # 温度=0：抽取要可复现——同一份公告必须产出同一份JSON，财务数字不允许"发挥"（仅非思考模式下生效）
DEEPSEEK_TIMEOUT = 180                    # LLM请求超时秒数：输出上限放大后响应可能变长，放宽到3分钟

# ---- 板块档案：代码前缀 → 板块 → 该板块的规则参数（质检按板块参数化的地基）----
# 依据：项目知识库《中国股市基础知识库》1.3代码规则 + 3.2涨跌幅表（2026-07已核对现行规则）
# limit=(跌幅下限, 涨幅上限)，注意新三板集合竞价是"不对称"的：跌50%/涨100%——网上写±50%的都是错的
BOARD_PROFILES = {
    "沪主板":  {"prefixes": ("600", "601", "603", "605"), "limit": (-0.10, 0.10),  # 沪市主板±10%（ST±5%，简化版未接简称表，见qc_quote注释）
               "wind": ".SH", "cninfo": ("sh", "sse")},                            # Wind后缀 + 巨潮(plate,column)参数
    "科创板":  {"prefixes": ("688", "689"), "limit": (-0.20, 0.20),                # 科创板±20%（含ST也是20%）
               "wind": ".SH", "cninfo": ("sh", "sse")},
    "深主板":  {"prefixes": ("000", "001", "002", "003"), "limit": (-0.10, 0.10),  # 深主板±10%（002/003是原中小板并入）
               "wind": ".SZ", "cninfo": ("sz", "szse")},
    "创业板":  {"prefixes": ("300", "301"), "limit": (-0.20, 0.20),                # 创业板±20%
               "wind": ".SZ", "cninfo": ("sz", "szse")},
    "北交所":  {"prefixes": ("920",), "limit": (-0.30, 0.30),                      # 北交所±30%（2025.10起全部统一920段）
               "wind": ".BJ", "cninfo": None},                                     # 巨潮路径未验证→None表示走Wind源【待核：巨潮对北交所的覆盖】
    "新三板":  {"prefixes": ("43", "83", "87"), "limit": (-0.50, 1.00),            # 集合竞价股：跌50%/涨100%不对称！做市股不设限（在规则里按转让方式分流）
               "wind": ".OC", "cninfo": None},                                     # 【待核】新三板Wind后缀外部常见.OC/.NQ两说，入职第一周以Wind内部代码规范为准
    "老三板":  {"prefixes": ("400", "420"), "limit": None,                         # 两网及退市板块，涨跌幅规则未核实→None，QT-02遇到会跳过并留痕【待核】
               "wind": ".OC", "cninfo": None},                                     # 【待核】老三板Wind后缀
    "B股沪":  {"prefixes": ("900",), "limit": (-0.10, 0.10), "wind": ".SH", "cninfo": ("sh", "sse")},  # 沪B（美元计价）
    "B股深":  {"prefixes": ("200",), "limit": (-0.10, 0.10), "wind": ".SZ", "cninfo": ("sz", "szse")},  # 深B（港币计价）
}


def infer_board(code):
    """代码 → (板块名, 板块档案)。前缀即元数据：这是证券主数据的第一课。
    注意历史陷阱：2025.10切码前，83/87开头可能是北交所存量股（如833819颖泰生物→920819）；
    切码完成后43/83/87段=纯新三板挂牌公司。查历史数据时这个映射要带时间维度——此处按现行规则。"""
    s = str(code)                                                    # 统一成字符串
    for name, prof in BOARD_PROFILES.items():                        # 逐板块试前缀
        if any(s.startswith(p) for p in prof["prefixes"]):           # 命中任一前缀
            return name, prof                                        # 返回板块名和参数档案
    return "未知", None                                              # 不认识的代码段：交给调用方决定报错还是跳过


def to_wind_code(code):
    """6位代码 → Wind代码（带市场后缀，如 600519.SH / 920002.BJ / 430047.OC）。"""
    board, prof = infer_board(code)                                  # 先识别板块
    if prof is None:                                                 # 不认识的段
        raise ValueError(f"无法识别板块，拼不出Wind代码：{code}")
    return f"{code}{prof['wind']}", board                            # 拼后缀，同时把板块名给出去（下游质检要用）

_last_request_ts = 0.0               # 上次请求时间戳（限速器的记忆）


def load_deepseek_key():
    """读Key：环境变量 DEEPSEEK_KEY 优先，其次同目录 deepseek_key.txt；都没有返回None。"""
    key = os.environ.get("DEEPSEEK_KEY")                             # 查环境变量
    if key:
        return key.strip()                                           # 去空白返回
    if os.path.exists("deepseek_key.txt"):                           # 查Key文件
        with open("deepseek_key.txt", encoding="utf-8") as f:
            return f.read().strip()
    return None                                                      # 没配Key


# ---------- 网络：限速 + 重试 ----------

def http_request(method, url, **kwargs):
    """所有对外请求的唯一入口：先限速，失败按指数退避重试。"""
    global _last_request_ts                                          # 要改模块级变量
    for attempt in range(1, MAX_RETRY + 1):                          # 最多试 MAX_RETRY 次
        wait = MIN_INTERVAL - (time.time() - _last_request_ts)       # 离满1秒还差多少
        if wait > 0:
            time.sleep(wait)                                         # 睡够再发
        try:
            _last_request_ts = time.time()                           # 记录本次请求时刻
            resp = requests.request(method, url, headers=HEADERS, timeout=TIMEOUT, **kwargs)  # 真正发请求
            if resp.status_code == 200:                              # 成功
                return resp
            print(f"    [重试{attempt}/{MAX_RETRY}] 状态码 {resp.status_code}")  # 非200进重试
        except requests.RequestException as e:                       # 超时/断连等网络异常
            print(f"    [重试{attempt}/{MAX_RETRY}] 网络异常 {type(e).__name__}")
        time.sleep(2 ** attempt)                                     # 指数退避：2/4/8秒
    raise RuntimeError(f"请求彻底失败：{url}")                        # 全失败就响亮地抛出


# ---------- 爬取 ----------

def route_market(code):
    """巨潮路径的市场路由：返回(plate, column)。改为查板块档案表——单一事实来源，不再重复写前缀。"""
    board, prof = infer_board(code)                                  # 识别板块
    if prof is None or prof["cninfo"] is None:                       # 不认识 或 巨潮路径不支持（北交所/新三板/老三板）
        raise ValueError(f"{code}（{board}）不走巨潮路径——新三板/北交所请用 --source wind；"
                         f"新三板法定披露平台是股转系统neeq.com.cn，巨潮覆盖【待核】")  # 明确指路，不硬猜
    return prof["cninfo"]                                            # (plate, column)


def get_org_id(code):
    """股票代码 → 巨潮机构ID（查公告的必备参数）。"""
    resp = http_request("post", "http://www.cninfo.com.cn/new/fulltextSearch/full",  # 全文检索接口
                        data={"searchkey": code, "sdate": "", "edate": "",           # 用代码当关键词，不限日期
                              "isfulltext": "false",                                 # 只搜标题
                              "sortName": "time", "sortType": "desc",                # 最新在前
                              "pageNum": 1, "pageSize": 1})                          # 只取1条
    items = resp.json().get("announcements") or []                   # 兜住接口返回null的情况
    if not items:
        raise RuntimeError(f"查不到 {code} 的orgId")
    if items[0].get("secCode") != code:                              # 防串号：搜索可能命中别家公告
        raise RuntimeError(f"orgId校验失败：返回{items[0].get('secCode')}而非{code}")
    return items[0]["orgId"]


def find_announcement(code, org_id, searchkeys, title_include, title_exclude=()):
    """按标题关键词检索最新一条合格公告。
    为什么用searchkey而不是分类浏览：实测发现①公告频率高的公司（比亚迪月月发产销快报+H股公告）
    会把分类近15条刷满，分红公告根本轮不到；②同一件事各家措辞不同（茅台叫'权益分派实施公告'，
    比亚迪叫'利润分配及资本公积金转增股本实施公告'）——所以searchkeys是一组词，逐个试到命中为止。"""
    plate, column = route_market(code)                               # 市场参数
    candidates = {}                                                  # 候选池：announcementId → 公告（顺带去重）
    for sk in searchkeys:                                            # 每个检索词都要查——不能命中即返回！
        # 教训（比亚迪实测）：早返回拿到的是"该词下最新"而非"整体最新"——它在"权益分派"措辞下
        # 最新停在2023年，2024年起改叫"利润分配及资本公积金转增股本实施公告"。所以先攒齐再比时间。
        resp = http_request("post", "http://www.cninfo.com.cn/new/hisAnnouncement/query",  # 历史公告接口
                            data={"stock": f"{code},{org_id}",       # "代码,orgId"格式
                                  "plate": plate, "column": column,
                                  "category": "",                    # 不用分类（不可靠），全靠searchkey
                                  "searchkey": sk,                   # 标题检索词
                                  "tabName": "fulltext", "pageSize": 15, "pageNum": 1,
                                  "seDate": "", "secid": "",
                                  "sortName": "time", "sortType": "desc",  # 显式按时间倒序（searchkey下默认是相关性排序！）
                                  "isHLtitle": "false"})             # 关掉<em>高亮标签，否则标题里插着HTML碎片，匹配会失败
        for it in (resp.json().get("announcements") or []):          # 该词下的结果
            title = it.get("announcementTitle", "")                  # 标题（已无高亮标签）
            if any(k in title for k in title_include) and not any(k in title for k in title_exclude):  # 白名单命中且不踩黑名单
                candidates[it.get("announcementId")] = it            # 进候选池（同ID自动去重）
    if not candidates:                                               # 所有词都没找到
        return None
    return max(candidates.values(), key=lambda it: it.get("announcementTime") or 0)  # 按公告时间戳取整体最新


def download_pdf(ann, code):
    """下载公告PDF到缓存目录；已存在直接复用。返回本地路径。
    注意：财务和股东两个数据集共用同一份年报摘要——第二个数据集会命中这里的缓存，一份PDF只下一次。"""
    os.makedirs(PDF_DIR, exist_ok=True)                              # 确保目录存在
    ann_id = str(ann.get("announcementId", "noid"))                  # 公告唯一ID做文件名
    path = os.path.join(PDF_DIR, f"{code}_{ann_id}.pdf")             # 缓存路径
    if os.path.exists(path):                                         # 缓存命中
        print(f"    [缓存命中] {os.path.basename(path)}")
        return path
    url = "http://static.cninfo.com.cn/" + ann["adjunctUrl"]         # PDF直链
    resp = http_request("get", url)                                  # 走限速+重试通道
    with open(path, "wb") as f:                                      # 二进制写
        f.write(resp.content)
    print(f"    [已下载] {os.path.basename(path)}（{len(resp.content)}字节）")
    return path


# ---------- PDF定位：关键词计分取Top页 ----------

def locate_text(pdf_path, keywords, top_k=4, max_chars=10000):
    """给每页按关键词出现次数计分，取分最高的top_k页（按原页序拼接）。
    比v1的'命中即全取'精准：年报摘要这类文档里，目标板块的页分数会显著高于路过页。"""
    scored = []                                                      # 存(分数, 页码, 文字)
    total_pages = 0                                                  # 记录总页数（兜底逻辑要用）
    with pdfplumber.open(pdf_path) as pdf:                           # 打开PDF
        total_pages = len(pdf.pages)
        for i, page in enumerate(pdf.pages):                         # 逐页
            text = page.extract_text() or ""                         # 扫描件页返回None，兜成空串
            score = sum(text.count(k) for k in keywords)             # 分数=各关键词出现次数之和（count比in更能区分"路过"和"主场"）
            if score > 0:
                scored.append((score, i + 1, text))                  # 页码从1计
        if not scored and total_pages <= 8:                          # 一页没中且文档很短（如权益分派公告）：全取兜底
            scored = [(1, i + 1, p.extract_text() or "") for i, p in enumerate(pdf.pages)]
    if not scored:                                                   # 长文档还一页没中：多半是扫描件
        raise RuntimeError("定位失败：无关键词命中，疑似扫描件PDF（生产环境应转OCR队列）")
    scored.sort(key=lambda x: -x[0])                                 # 按分数从高到低
    picked = sorted(scored[:top_k], key=lambda x: x[1])              # 取Top页后恢复页码顺序（阅读顺序对LLM重要）
    full = "\n".join(f"--- 第{n}页 ---\n{t}" for _, n, t in picked)  # 拼接，保留页码标记（provenance的最简形态）
    if len(full) < 50:                                               # 拼完还不足50字：内容为空
        raise RuntimeError("定位失败：提取文字过少，疑似扫描件PDF")
    return full[:max_chars]                                          # 封顶截断（Top页策略下正常远达不到；真溢出宁可截尾也别静默丢中段）


# ---------- LLM 抽取 ----------

def call_deepseek(text, api_key, prompt, json_mode=True, temperature=None):
    """调DeepSeek抽取。针对"股票公告抽取"的四类高发问题逐一设防：
    ①V4思考模式默认开启——抽取任务开着它=白烧推理token+拉长响应，且temperature在思考模式下被静默忽略
      → 显式关闭（非思考模式=原deepseek-chat的行为，你旧管道跑通的就是它）；
    ②长输出截断——十大股东列表是截断高发区，截断的JSON解析必错
      → max_tokens放到32K + 检测finish_reason=="length"，截断按失败处理不硬解析；
    ③输出混入解释文字/markdown围栏 → 官方JSON模式从源头约束（下游parse_llm_json仍保留剥围栏兜底，双保险）；
    ④JSON模式偶发返回空内容（官方文档已知提示）→ 自动重试一次。"""
    body = {"model": DEEPSEEK_MODEL,                                 # 模型名来自配置区，换模型改一行
            "thinking": {"type": "disabled"},                        # 显式关思考模式！V4默认enabled——这是本次改造最关键的一个参数
            "temperature": DEEPSEEK_TEMPERATURE if temperature is None else temperature,  # 默认取配置区的0；摘要等任务可传入微调值
            "max_tokens": DEEPSEEK_MAX_TOKENS,                       # 输出上限32K：防长列表截断（官方上限384K，需要更大改配置区）
            "messages": [{"role": "user", "content": prompt + text}]}  # 单轮对话：任务prompt + 输入文本
    if json_mode:                                                    # 抽取任务=要JSON；摘要任务=要Markdown散文，不能开这个
        body["response_format"] = {"type": "json_object"}            # JSON模式：强制合法JSON输出（要求prompt含"json"字样——抽取prompt写了"JSON对象"，满足）
    for attempt in (1, 2):                                           # 最多请求两次：第二次只为兜"偶发空内容"
        resp = requests.post("https://api.deepseek.com/chat/completions",  # 官方endpoint，V4沿用未变
                             headers={"Authorization": f"Bearer {api_key}",  # Key放请求头，Bearer固定写法
                                      "Content-Type": "application/json"},   # 请求体是JSON
                             json=body, timeout=DEEPSEEK_TIMEOUT)    # 超时用配置区常量
        resp.raise_for_status()                                      # 非200响亮抛出（401=Key错 / 402=余额不足 / 429=限流，错误码文档可查）
        choice = resp.json()["choices"][0]                           # 取第一个候选回复
        if choice.get("finish_reason") == "length":                  # 生成到max_tokens被硬切断
            raise RuntimeError(f"输出被截断(finish_reason=length)：已达max_tokens={DEEPSEEK_MAX_TOKENS}，"
                               "截断的JSON不可解析——去core.py配置区调大上限，或减小定位文本")  # 明确失败并给出修法
        content = (choice["message"].get("content") or "").strip()   # 回复正文（None兜成空串再去空白）
        if content:                                                  # 拿到非空内容
            return content                                           # 交给下游解析
        print(f"    [LLM重试{attempt}/2] 模型返回空内容")             # JSON模式偶发空内容：打印后重试
    raise RuntimeError("模型连续两次返回空内容，本任务失败")          # 两次都空：抛给上层错误隔离，批次继续


def parse_llm_json(raw):
    """剥```围栏 → 截取首尾大括号 → json.loads。失败抛异常，由调用方落盘排查。"""
    cleaned = re.sub(r"```(?:json)?", "", raw).strip()               # 删围栏标记
    start, end = cleaned.find("{"), cleaned.rfind("}")               # 定位JSON边界
    if start == -1 or end == -1:
        raise ValueError("模型输出里找不到JSON对象")
    return json.loads(cleaned[start:end + 1])                        # 解析成字典


# ---------- 数值/日期解析工具 ----------

def num(v):
    """稳妥转float：None返回None；'一亿股'这类转不动的也返回None（是否算错由质检规则决定，这里只负责转换）。"""
    if v is None:                                                    # 空值
        return None
    if isinstance(v, float) and v != v:                              # NaN的唯一特征是自己不等于自己——Wind取数的缺失值常以NaN出现，按"缺失"处理
        return None
    if isinstance(v, (int, float)):                                  # 已是数字
        return float(v)
    s = str(v).replace(",", "").replace("元", "").replace("%", "").strip()  # 去千分位/单位符号
    try:
        return float(s)                                              # 尝试转换
    except ValueError:                                               # 含中文数字等转不动
        return None


def to_date(v):
    """'YYYY-MM-DD' → date对象；格式不符返回None。"""
    try:
        return datetime.strptime(str(v), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


# ---------- 通用质检（GX系列）：每个数据集都要过的前置关卡 ----------
# 这里就是练习1暴露的两个洞的修复位置：
#   洞1(覆盖缺口)：v1只对3个字段查可解析性 → 现在numeric_fields由数据集配置声明，铺满全部数值字段
#   洞2(静默跳过)：missing和unparseable是两回事——None放行（后续规则自行决定跳过并info留痕），
#                  非None但转不成数字 = 必错 → block

def run_generic_qc(record, ds, task_code):
    """通用规则。record=抽取结果字典，ds=数据集配置，task_code=本任务的股票代码。"""
    issues = []                                                      # 收集问题：(规则ID, 级别, 说明)

    # GX-01【对应规则库FM-01】必填字段非空
    for field in ds["required_fields"]:                              # 必填清单来自数据集配置
        if not record.get(field):                                    # None/空串都算缺
            issues.append(("GX-01", "block", f"必填字段 {field} 为空"))

    # GX-02【对应规则库FM-05】数值字段：值存在就必须可解析（练习1的修复本尊）
    for field in ds["numeric_fields"]:                               # 数值清单来自数据集配置——声明式覆盖，加字段=改配置
        v = record.get(field)                                        # 取值
        if v is not None and num(v) is None:                         # 非空却转不成数字："一亿股"从此无处可逃
            issues.append(("GX-02", "block", f"{field} 无法解析为数字：{v!r}"))

    # GX-03【对应规则库FM-02】代码格式：6位数字
    if record.get("sec_code") and not re.fullmatch(r"\d{6}", str(record["sec_code"])):  # fullmatch=整串匹配
        issues.append(("GX-03", "block", f"代码格式非法：{record['sec_code']}"))

    # GX-04【防串号】抽出来的代码必须等于任务代码——防止PDF拿错/模型幻觉把别家数据安到这家头上
    if record.get("sec_code") and task_code and str(record["sec_code"]) != str(task_code):
        issues.append(("GX-04", "block", f"抽取代码{record['sec_code']}与任务代码{task_code}不符（疑似串号）"))

    # GX-05【对应规则库FM-03/FM-04】报告期合法：只能是季末日，且不得晚于今天
    if record.get("report_date"):                                    # 带报告期的记录（财务/股东/档案类）才检查
        d = to_date(record["report_date"])                           # 解析日期
        if d is None:                                                # 格式都不对
            issues.append(("GX-05", "block", f"report_date 无法解析：{record['report_date']!r}"))
        else:
            if (d.month, d.day) not in ((3, 31), (6, 30), (9, 30), (12, 31)):  # 报告期末只能是四个季末日
                issues.append(("GX-05", "block", f"报告期 {d} 不是合法季末日（0331/0630/0930/1231）"))
            if d > datetime.now().date():                            # 报告期出现在未来=必错（公告日期倒挂的典型症状）
                issues.append(("GX-05", "block", f"报告期 {d} 晚于今天，日期倒挂"))

    return issues                                                    # 交回给调度方，再叠加数据集专属规则
