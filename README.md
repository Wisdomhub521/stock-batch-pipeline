# 批量股票数据管道 v3（stock-batch-pipeline）

**双数据源 × 五数据集 × 质检 × 总报告 × 可选 DeepSeek 摘要。**
巨潮公告链路（沪深）原样保留；新增 Wind 终端直取链路（覆盖新三板/北交所，上岗直接用）；新增行情、证券档案两个新三板主场数据集；新增每股"数据摘要"生成。全程裸 Python，VS Code 直接跑。

```
                    ┌── --source cninfo ──> 爬公告PDF → 定位 → DeepSeek抽取 ─┐
股票清单 × 数据集 ──┤                                                        ├─> 质检(GX+专属) → 总报告+CSV → (可选)DeepSeek摘要
                    └── --source wind ────> WindPy直取结构化数据 ────────────┘
```

## 文件地图（7 个代码/清单文件）

| 文件 | 角色 | v3 变化 |
|---|---|---|
| core.py | 地基：网络、爬取、定位、LLM通道、通用质检、**板块识别引擎** | 改 |
| datasets.py | 数据集注册表：5 个数据集的配置+prompt+专属规则+演示数据 | 改（+quote/+profile/+FN-06/07） |
| batch_pipeline.py | 调度：批量、断点续跑、错误隔离、报告、CSV、摘要编排 | 改（--source/--summary/--rpt） |
| wind_source.py | **新增**：Wind 适配层，字段名集中在 FIELD_MAPS | 新 |
| summarizer.py | **新增**：DeepSeek 数据摘要（反编造铁律） | 新 |
| stocks.txt / neeq.txt | 沪深清单 / 新三板北交所清单 | 改/新 |

## 跑法速查

```
python batch_pipeline.py --demo                                  # 30秒离线验证：5数据集演示数据→质检→总报告
python batch_pipeline.py --demo --summary                        # 额外打印"摘要将发给模型的完整prompt"（不调用不花钱）
python batch_pipeline.py --list stocks.txt                       # 巨潮源：沪深 × 分红/财务/股东
python batch_pipeline.py --list stocks.txt --summary             # 同上 + 每股生成数据摘要（需DeepSeek Key）
python batch_pipeline.py --list neeq.txt --source wind           # Wind源：新三板/北交所 × 全部5数据集（公司工位跑）
python batch_pipeline.py 920002 --source wind --datasets quote,profile   # 单只北交所股票的行情+档案质检
python batch_pipeline.py --list stocks.txt --force               # 无视已有结果强制重跑（换数据源重跑同任务也要加它）
```

产出：`results/批次汇总报告.txt`、`results/汇总_*.csv`（utf-8-sig，Excel 直开）、`results/json/`（逐任务结果=断点标记）、`results/摘要/*.md`。

## v3 改动清单（都改了哪些部分）

**core.py**
1. 新增 `BOARD_PROFILES` 板块档案表 + `infer_board()` + `to_wind_code()`：代码前缀→板块→该板块参数（涨跌幅、Wind后缀、巨潮支持性）的**单一事实来源**。新三板集合竞价的不对称限制（跌50%/涨100%）就配置在这。
2. `route_market()` 改为查档案表；北交所/新三板/老三板会明确指路"用 --source wind"而不是硬猜。
3. `num()` 新增 NaN 识别（`v != v`）：Wind 取数的缺失值常以 NaN 出现，统一当"缺失"处理。
4. 通用质检新增 **GX-05**（对应你规则库 FM-03/FM-04）：report_date 必须是季末日（0331/0630/0930/1231）且不晚于今天。
5. `call_deepseek()` 增加 `json_mode` / `temperature` 参数：抽取走 JSON 模式+温度0，摘要走散文模式+温度0.3。

**datasets.py**
6. 追加数据集 **quote（行情质检）** 与 **profile（证券档案）**，均标 `wind_only`（不走公告PDF链路）；各配演示数据。
7. `qc_financial` 新增 **FN-06**（新三板季报非强制，Q1/Q3 报告期 info 留痕提示核口径【待核现行规则】）与 **FN-07**（你规则库 UN-03 的落地：总资产/总市值数量级反推，锚来自 Wind 的 mkt_cap）。

**batch_pipeline.py**
8. 新开关：`--source cninfo|wind`、`--summary`、`--rpt YYYYMMDD`；`--datasets` 缺省时按源给默认（wind=全五，cninfo=走公告的三个）。
9. `process_task` 双链路分叉：wind 直取跳过定位/LLM，**与巨潮链路汇合于同一个质检出口**——质检、报告、CSV 三层零改动复用。
10. 合规闸门：`--source wind` + `--summary` 同开时强制人工确认；非交互环境默认拒绝。

## 新三板规则清单（映射你的规则库与知识库）

| 规则 | 内容 | 级别 | 来源/对应 |
|---|---|---|---|
| QT-02 | 涨跌幅按板块卡限：新三板集合竞价 **-50%/+100% 不对称**；做市不设限（info跳过）；北交所±30%；越界报警文案先指向"查公司行动" | block | 知识库3.2表 + 附录B建议规则 |
| QT-03 | **无成交 ≠ 缺数据**：量为0/空是新三板常态，info留痕；有量无额=矛盾block | info/block | 知识库10.6 |
| QT-01 | 四价逻辑：high为最高、low为最低、有成交时价格为正 | block | 通识 |
| QT-04 | 均价夹逼 amount/volume∈[low,high]：**手/股、元/千元口径错的照妖镜** | warn | UN-03数量级思想 |
| QT-05 | 停牌却有成交=状态矛盾 | warn | 知识库3.5 |
| PF-01 | 分层枚举 {创新层,基础层}；出现"精选层"=历史串期（2021.11已平移北交所） | block | 知识库10.1/10.3 |
| PF-03 | **挂牌≠上市**：北交所挂牌日≤上市日；新三板不该有上市日期 | block/warn | 知识库10.2 |
| PF-02/04/05 | 转让方式枚举 / 主办券商非空 / 生命周期日期可解析 | block/warn | 知识库3.4、5.4 |
| GX-05 | 报告期=季末日且不在未来 | block | 规则库FM-03/04 |
| FN-06 | 新三板季报非强制→Q1/Q3报告期留痕核口径 | info | 知识库5.1【待核】 |
| FN-07 | 总资产/总市值>1000倍或<0.001=单位必错 | warn | 规则库UN-03 |

`--demo` 的震撼教育已内置：同样的行情，**新三板 +85% 判 PASS、沪主板 +25% 判 BLOCK**——阈值不带板块维度的质检系统在你们组活不过一天。

## Wind 源使用（上岗后）

**前置条件**：公司电脑装有 Wind 金融终端且已登录；WindPy 插件在终端里装（量化 → API接口 → 修复/安装Python插件），**不是 pip install**；账号需有 API 权限（部分套餐单独开通【待核】）。

**第一天核对工作流（10分钟）**：终端 → 量化 → API接口 → **代码生成器** → 选 wss/wsd/wset → 左侧勾字段 → 生成 Python → 把真实字段助记符对照 `wind_source.py` 的 **FIELD_MAPS** 逐个替换。所有拿不准的字段都已标【待核】且集中在这一处，改完全局生效。行情组字段（pre_close/open/high/low/close/volume/amt）确定度中-高；财务组逐个过一遍；**分红组口径最绕**（每股vs每10股、预案vs实施、年度归属），整组待核——核对前跑 dividend 会得到"字段缺失"的质检留痕，这是设计好的"未完成但诚实"状态，留痕清单就是你的待办。

**合规红线**：Wind 数据受服务合同约束，**能否把 Wind 取出的数据发给外部 LLM（DeepSeek）以公司内部口径为准【待核·上岗第一周问清】**。本工具在 wind+summary 同开时强制确认，默认拒绝。巨潮公告是公开披露信息，喂 DeepSeek 无此顾虑。

**其他注意**：WindPy 有每日取数配额（按账号）；`--rpt 20251231` 可指定报告期，缺省自动取最近应披露年报（5月为界）。

## DeepSeek 摘要（--summary）

给每只股票生成一份"**数据的摘要，不是观点的研报**"，落在 `results/摘要/{代码}_摘要.md`。五条铁律写死在 prompt：只用输入数字、缺失写"未披露"、禁止行业地位等外部知识、BLOCK 数据不得引用（WARN 须括注）、固定四节（经营业绩/盈利质量/股东与分红/**数据质量说明**）≤450字。质检结论随数据一起喂给模型——第四节会如实写明本次数据的 warn/block 情况，这是数据岗摘要与营销文案的分界线。先跑 `--demo --summary` 看 prompt 预览再花钱。

## 模型与参数（core.py 顶部配置区）

模型 `deepseek-v4-flash`；**旧名 deepseek-chat/deepseek-reasoner 已于 2026-07-24 计划停用**。关键参数：`thinking: disabled`（V4 默认开思考，抽取任务必须关：白烧 token 且温度失效）、`temperature: 0`（抽取）/`0.3`（摘要）、`max_tokens: 32000`（官方上限 384K；配 finish_reason==length 截断检测）、`response_format: json_object`（仅抽取；摘要走散文）。价格以 platform.deepseek.com 现查为准。

## 断点续跑

`results/json/{代码}_{数据集}.json` 即进度标记；重跑时已有结果"复用+按最新规则重新质检"。**结果文件不区分来源**：同一任务换 `--source` 重跑请加 `--force`。

## 坑档案（实测抓到的，均已修）

1. 分类浏览不可靠（比亚迪被H股公告/产销快报刷屏）→ searchkey 检索；2. 措辞不统一（权益分派 vs 利润分配…实施公告）→ 多词候选池；3. "命中即返回"拿到旧公告 → 按公告时间戳全局取新；4. isHLtitle 默认插 `<em>` 标签 → 显式 false；5. searchkey 下默认相关性排序 → 显式按时间；6. 沪市实施公告用"每股"口径 → prompt 强制×10 + DV-01 盯防；7. 开发中真实 503 被指数退避消化；8.（v3 新）Wind 缺失值是 NaN → num() 识别；9.（v3 新）V4 思考模式默认开启 → 显式关闭。

## 练习1修复存档

v1 里 `base_shares="一亿股"` 漏网 = 覆盖缺口（规则没铺满字段）+ 静默跳过（不可解析被当缺失无声 skip）。修法三件套已成为本项目地基：GX-02 按 `numeric_fields` 声明式清单铺满；missing≠unparseable；skip 必留痕（info 级）。`--demo` 的 dividend 记录3 永久保留这颗子弹。

## 与 REFACTOR_SPEC 的借鉴关系

借了：纵向切片（数据集注册表）、状态机断点续跑、错误隔离/dead letter、三级报警。v3 又借了：**多源 adapter**（wind_source 即 SPEC 里 source 层的第一个真实现——当初"刻意没借"的名单里它毕业了）。仍没借：数据库、YAML 规则引擎——等清单破几百只再说。

## 已知限制（诚实清单）

巨潮链路只支持沪深；Wind 链路字段助记符待终端核对（FIELD_MAPS）；dividend 的 Wind 路径核对前是骨架态；ST 股涨跌幅收窄未处理（需简称历史表）；老三板涨跌幅规则【待核】；扫描件 PDF 不处理；每数据集只取最新一条公告；本工具未在 Wind 终端环境实测——第一次工位运行的报错请连 ErrorCode 一起记录。

## 上 GitHub

与 v1/v2 同法（v1 README 第四步）。提交前 `git status` 确认 `deepseek_key.txt`、`data/`、`results/` 不在列表——**neeq.txt/stocks.txt 里如果写了公司内部关注清单，也考虑是否该进 .gitignore**（清单本身可能是敏感信息，这是数据岗的职业嗅觉）。
