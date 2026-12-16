# 第二批和按题补充的 20 个内容来源

`collector.expansion` 提供 20 个来源。2026 年 12 月 14 日在开发机使用统一 HTTPS 读取器抽查，另测单条港交所 PDF。以下记录合并了对同一入口的重试。它说明哪些模板有真实样本，不能据此推算线上可用率。

| 来源键与入口 | 实测 | 采集范围和限制 |
| --- | --- | --- |
| [anthropic_research](https://www.anthropic.com/research) | 2 篇正文 | 只选研究详情，跳过团队页和无标题图片。优先用页面可见日期，保留论文与仓库链接。与同站新闻、工程文共用 `original_publisher=Anthropic`。 |
| [google_research](https://research.google/blog/) | 重试得到 2 篇正文 | 从卡片分开读取标题和日期，详情保留作者、正文、论文与实现链接。年份、标签和 RSS 路径不作为文章。部分请求超时。 |
| [mistral](https://mistral.ai/news/) | 索引超时或解析到非公网地址 | 只收新闻详情。页面给出栏目时保留 `release_type`，未自动断定是否为合作公告。另查官网站点地图也被地址检查拦截。 |
| [meta_ai](https://ai.meta.com/blog/) | 非公网地址 | 只收单篇博客，保存作者、发布日期、报告与模型卡链接。博客、RSS 和站点地图均未通过本机地址校验。 |
| [artificial_analysis](https://artificialanalysis.ai/data-api) | 默认关闭 | 授权后可读取模型 API，按模型 ID 区分条目。未使用真实密钥，定价、版本及接口权限仍须按账号核对。 |
| [nvidia_news](https://nvidianews.nvidia.com/news?c=21926) | 2 篇正文 | 采用官网的 Press releases 分类。普通新闻索引与主 RSS 抽查时都以企业博客为主。保留正式声明及资料链接，厂商声明不能当第三方实测。 |
| [tomshardware](https://www.tomshardware.com/feeds/tag/semiconductors) | 2 篇公开全文 | 仅当订阅源明确标为免费且非赞助，才读取独立的 `content:encoded` 多段全文。保留作者、时间及原始引用。付费、赞助、隐藏段落及摘要不作正文。 |
| [bea](https://www.bea.gov/news/current-releases) | 2 篇正文，另核验 GDP 与个人收支详情 | 只收 GDP、PCE、个人收支相关报告，范围包括州及县。保留统计表、单位、脚注、原文件链接及带时区的发布时间。标题跳过通用的 News Release 字样。 |
| [hkexnews](https://www.hkexnews.hk/listedco/listconews/index/lci.html) | 2 条披露索引和 1 份指定 PDF | 只读港交所英文主板最新公告索引的第一页。保留证券代码、发行人、类别、香港发布时间和原件链接。不会把中文副本再算一次。单条文件限制见下文。 |
| [meti](https://www.meti.go.jp/english/press/) | HTTP 403 | 英文稿按年度与发布编号识别，保留公告正文及附件链接。英文首页、年度目录及 RSS 候选入口均返回 403，未核实日文对应稿。 |
| [rbi](https://www.rbi.org.in/Scripts/AnnualReportPublications.aspx) | HTTP 403 | 分开读取年报章节与[新闻稿](https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx)，保留表号、表头、单位及原文。另查官方新站及 RSS 仍返回 403。 |
| [cna](https://www.channelnewsasia.com/rss) | 默认关闭 | 仅在确认适用的授权后读取亚洲及商业 RSS 的标题、日期、链接。没有文章访问路径。说明页在本机超时，未验证实际订阅栏目。 |
| [mas](https://www.mas.gov.sg/news) | 维护页 | 公告类别取自新闻详情路径，保留日期与原文。首页、新闻、RSS 和站点地图抽查均返回 HTTP 200 的维护页，按索引失败处理。 |
| [bcb](https://www.bcb.gov.br/controleinflacao/comunicadoscopom) | 2 条利率数据 | [葡语公告索引](https://www.bcb.gov.br/api/servico/sitebcb/copom/comunicados?quantidade=25)与[利率历史表](https://www.bcb.gov.br/api/servico/sitebcb/historicotaxasjuros)按会议编号、日期关联，最多 25 次。仅在有上一次会议数据时计算基点变化。英文页面依赖脚本，未重复采集译文或纪要。 |
| [uk_cma](https://www.gov.uk/cma-cases) | 2 篇案件正文 | 保留首次公布、最后更新、案件状态、阶段、表格与裁决附件链接。对同一案的后续变化保留版本。不会把初审结论当作终裁。 |
| [uk_nao](https://www.nao.org.uk/reports/) | 2 篇报告网页正文 | 采集报告网页的背景、范围、结论和 PDF 链接。未读取 PDF 内页，网页未公布的表号或金额不能引用。 |
| [esa](https://www.esa.int/Newsroom/Press_Releases) | 网络错误 | 只收新闻室正式新闻稿，多段文字块按页面顺序合并。另查新闻室和 RSS 也未取得可读页。 |
| [science_news](https://www.science.org/rss/news_current.xml) | 2 条线索 | 官方 RSS 提供标题、署名、日期和 DOI。新闻页与详情返回 403，未复用描述或付费文本。 |
| [nature_news](https://www.nature.com/nature.rss) | 2 条受限线索 | 匿名访客会话只允许返回同一篇文章。正文必须明确公开，且栏目为新闻。 |
| [nature_research](https://www.nature.com/nature.rss) | 1 篇公开论文、3 条受限线索 | 独立保存公开研究论文，排除勘误和撤稿，详见[访问权限核验](public-sources-check.md)。 |

## 数据边界

- `collect(source, limit=25, url=None, include_details=True)` 返回记录和阶段统计。关掉详情时只保留索引线索。指定 URL 时最多返回一条，单条读取不允许任意域名、栏目页、跟踪参数或外部附件。会议公告共用一个 URL，批量用 `event_key` 区分各次会议，单条取最近会议。
- 日期只精确到天时保留 `article_date`。原文或订阅源有明确时区时使用 `article_published_at`。没写作者就留空。表格按行保留文字，未换算原文币种，未自动比对跨站 DOI。
- `lead` 只有索引或详情元数据，正文为空。`dataset` 是结构化材料，包括披露摘要字段和带页号的 PDF 抽样。只有公开正文才使用 `article`。RSS 描述、登录提示和被隐藏的段落不进入正文。站点返回 401、403、429 或被拒绝的跳转后，同批其余条目只保留索引。
- 港交所批量采集只读索引。指定单条 PDF 时，验证原站固定路径、MIME、文件头和 3 MiB 上限，再用单独的 Python 进程读取前 5 页，每页至多 12,000 个字符。原文中的单位保留在对应页，附件记录页码及总页数。进程墙钟限时 8 秒，CPU 软限 4 秒、硬限 5 秒，Linux 地址空间上限 384 MiB，macOS 每 20 毫秒检查驻留内存。加密、扫描件、超限或读取失败时，保留已发现的披露字段并记录原因。不做 OCR 或数字推算。
- 失败记录含 `stage`、`reason`、`url` 和可用的 HTTP 状态。上表未取得正文或索引的站点只有离线结构样本覆盖，需在实际部署网络复测。不会绕开地址校验、登录、付费或访问限制。

## 条件来源

CNA 订阅源有用途限制。确认实际使用许可后方可设置 `HOTDAY_CNA_RSS_AUTHORIZED=1`。开关只允许读取订阅元数据，程序不会请求 CNA 文章正文。

Artificial Analysis 须先核对账号授权、费用与额度。只有同时设置 `HOTDAY_ARTIFICIAL_ANALYSIS_AUTHORIZED=1` 和 `ARTIFICIAL_ANALYSIS_API_KEY`，程序才会向固定的 `https://artificialanalysis.ai/api/v2/data/llms/models` 发送密钥头。价格、吞吐量、首字延时和测评分数按接口原字段保存。没有提供的服务商、基准版本或时间不会推测。启用配置后需重新加载采集服务的来源目录。

## 离线验收

在仓库根目录运行以下命令。测试使用本地页面片段、模拟传输和程序生成的 7 页 PDF，不访问外部站点或数据库。

```sh
uv run --python 3.12 --with bs4 --with lxml --with aiohttp --with pypdf==7.4.0 \
  python -m unittest discover -s tests -p 'test_content_expansion*.py' -v
```

## 12 月 14 日服务器复测（洛杉矶时间）

本次补充了真实页面样本。下表更新前文开发机初次抽查的结果。[完整网络对照记录](content-network-check.md)包含代理池及 HTTP 客户端的实测差异。

| 来源 | 已核实的行为 |
|---|---|
| Mistral | 改用[官方 RSS](https://mistral.ai/news/rss)读取标题和发布时间，本次有 99 条。正文优先从文章容器提取，排除订阅表单和页尾。抽样两篇，均取得带时区的日期、正文和表格。 |
| Meta AI | 服务器直连与代理均可读取。识别当前正文容器和署名栏日期，去除邮件订阅提示。首页认出 5 个文章地址，抽查两篇均发表于 2026 年 7 月，不能计作 12 月新稿。 |
| 印度央行 | 新闻稿和年报的索引分别发现 63 和 25 个不同链接。优先当期公告，避免年报章节用尽全部候选名额。从公告表头提取实际标题和发布日期，拆开布局表格。两篇公告分别有 4 张和 1 张数据表。只有 PDF 链接的章节保留线索。 |
| 欧洲航天局 | 旧入口 301 跳转至[媒体通告](https://www.esa.int/news-media/media/media-advisories)。改用页面标明的公开列表接口获取 20 条记录，限定本域的通告路径。保留旧新闻稿地址的单条解析能力。新版通告单独标记 `media_advisory`，包括媒体活动邀请，不等同于科研成果发布。 |

Science 的订阅返回 10 条，详情返回验证页。Nature 订阅中有 44 个链接符合新闻路径，详情跳转到身份认证站点。METI 返回 403，MAS 返回 HTTP 200 的维护页面。这四家均未验证新的公开正文。

### Nature Research 官方 PDF 与历史补采

`nature_research` 的详情任务按 DOI 查 OpenAlex，再用 Crossref 核对开放论文的正式出版版本、标题、许可生效时间和官方 PDF 地址。只访问按 DOI 构造的 Nature 官方地址，直连使用 curl_cffi。每篇使用独立的匿名会话。仅取目录、网络诊断和 Nature News 不触发 PDF 下载。

仅接收 CC BY 4.0 与 CC BY-NC-ND 4.0，且 PDF 首页标识和文内许可须一致。文件上限 64 MiB，页数限制为 2–128。pypdf 失败或结果不合格时用独立进程运行 pypdfium2，任一页没有文本就不标为完整。保留分页文本、原始链接、作者、许可、文件哈希、页数及解析器名称，未保存 PDF 二进制。文本提取不保留原版排版、图像和交互对象。

- `complete` 表示 CC BY 正文可从文章接口读取。引用时请保留作者、来源和许可，标明修改。
- `noncommercial_only` 表示 CC BY-NC-ND 文本仅作非商业查阅。数据库缓存 `content.nature_pdf` 不接入文章、任务结果和快照接口。不得把该表作为内容生产或向量索引的数据源。
- 其他状态保留标题和已有摘要。元数据异常、超时与解析失败可重试。每次详情任务均重新核验开放状态，确认许可后可复用 30 天内同一篇、同一标题和许可的解析结果。

先应用 `etl/content.sql` 并更新 worker 镜像。在 worker 环境执行以下命令。第一条预览，第二条将历史记录提交到现有低优先级队列，第三条可以再次检查以前没有开放许可的论文。

```sh
python -m collector.nature_backfill
python -m collector.nature_backfill --apply --limit 25
python -m collector.nature_backfill --recheck --limit 25
```

用输出中的 `after` 作为下一页的 `--after` 值。预览默认不写数据库。已排队或执行中的同一链接会跳过。每篇任务的 `stats.fulltext`、`pdf_downloaded`、`pdf_cached` 可用于核对结果。旧版本和已有快照保持不变。

### 公开版本与定期补采

Nature 研究论文继续使用出版 DOI 和原始摘要。目录任务首先处理正式版。未获全文时，调度器按 DOI 提交低优先级的单篇任务，文章离开 RSS 后仍能检查。时间按 UTC 出版日计算，第一次发现立即查，以后检查第 3、7、14、30、90、180、365 天。错过的日期合并检查。部分渠道失败时提前至 24 小时内重查，整轮不可用时 6 小时后重试。重复刷新目录不会重新开始计时。正式版、已隔离的非商业全文和撤稿停止定期检查。

- PMC 用 DOI 查询 PMCID 并核对 NCBI XML。Europe PMC 检索作者、主题或关联 DOI，必要时回退到 PMID。只提取符合条件的正文段落，摘要和附件不能充当正文。
- arXiv 同时按 DOI、作者和标题词查找。自动采用须满足索引及版本页均指向出版 DOI，版本页明确许可，PDF 首页编号、标题及作者相符。标题相近的其他结果只供复核。
- bioRxiv、medRxiv 查询正式 DOI 与预印本的对应关系，核对最新版本及 PDF。Crossref 查询 is-preprint-of，含 Research Square，关联至 Europe PMC 的公开 XML。OpenAlex 仅对允许的机构库地址验证 PDF。OpenAIRE 提供候选链接。一般网页、机构新闻、无许可或不明确的稿件不能作为正文。
- 公开渠道自动采用范围为 CC BY 4.0。正文的来源、题名、编号、版本、许可分别见 fulltext_source、fulltext_title、fulltext_id、fulltext_version、fulltext_license_url。license_scope 指向适用版本，不得把预印本授权写到期刊版。机构介绍只提供 related_reading 链接。version_note 可记录经核对的版本差异。
- 正式版对应 publishedVersion，作者接收稿对应 acceptedVersion，原始投稿稿对应 submittedVersion。文章 API 支持 content_status=complete、accepted_manuscript、preprint 分开查询。查询摘要或目录时不用下载全文。content.nature_review 保存各 DOI 的下次检查日期、最近任务及渠道结果，任务统计 public_lookup 保留各站状态和候选。旧快照保持不变。

### Europe PMC 网络与重试

仅 Europe PMC 的检索和全文 XML 使用这一策略。优先由 curl_cffi 直连，超时 35 秒。遇到网络超时、临时 DNS 错误、408、500、502、503、504 或缺少有效结果列表的响应时，等待 3–5 秒后用 aiohttp 经已有代理对同一地址再试一次，超时 30 秒。代理未配置时不切换。每次请求保留 TLS 和目标地址检查。429 不切换代理，遵守 Retry-After，未给出时同一 worker 进程暂停该渠道 60 秒。503 等返回的 Retry-After 超过 10 秒时直接推迟。拒绝访问、验证页及证书错误不重试。

公开版本任务中，Europe PMC 发现查询、PMID 补查和 XML 合计最多 105 秒。单渠道失败不会清空其他来源的结果。未取得正式全文时，若该渠道连续出现临时错误，按 30 分钟、2 小时、6 小时提前重查，之后回到原有部分失败检查周期。服务器要求更长等待时优先遵守。成功后重置失败次数。常规 RSS 更新不覆盖补采日期。

查看 content.collection_run.stats 的 network.attempts，按 host 为 www.ebi.ac.uk 筛选，再按 client、route 汇总 status、reason 和 ms。network.retry_reasons 记录重试原因，public_lookup.checks 区分发现查询和 PMID 回退，content.nature_review.evidence 保存该 DOI 的连续失败次数。
