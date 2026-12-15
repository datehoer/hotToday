# hotToday 运维后台

[English](README.md) · **简体中文** · [项目说明](../README.zh-CN.md)

基于 Next.js 的运维后台，包含运行概况、来源状态、AI 修复与对话、服务状态和配置。代码位于 `ops/`，独立于 Python 爬虫镜像部署。[查看后台示例截图](../README.zh-CN.md#后台示例)。

## 本地配置

使用 Node.js 22 和 pnpm。安装依赖后，在本目录创建被 Git 忽略的 `.env.local`：

```dotenv
PGHOST=127.0.0.1
PGPORT=5432
PGDATABASE=hotday
PGUSER=hottoday_readonly
PGPASSWORD=''
AUTH_USER=admin
AUTH_PASSWORD_HASH=''
AUTH_SECRET=''
REDIS_URL=redis://127.0.0.1:6379
HOTTODAY_DIR=/absolute/path/to/hotToday
SUBPOOL_CONF=/absolute/path/to/subpool.conf
SUBPOOL_STATS=http://127.0.0.1:9090/stats
```

填写自己的数据库密码与认证配置。后台使用 node-postgres 的 `PGHOST`、`PGPASSWORD` 命名；Python 配置模板使用 `PG_HOST`、`PG_PASSWORD`，两者不同。数据库只读账号需要查询 `ops`、各来源表与 `hot_topic` 的权限，也要覆盖爬虫以后创建的新表。

在本地生成 `AUTH_SECRET`：

```bash
node -e 'console.log(require("node:crypto").randomBytes(32).toString("base64url"))'
```

在 Bash 中运行下面的命令生成 `AUTH_PASSWORD_HASH`。密码不会回显或放进命令参数；将输出的 `scrypt:…` 值填入 `.env.local`：

```bash
read -r -s -p 'New admin password: ' OPS_PASSWORD
printf '\n'
printf '%s' "$OPS_PASSWORD" | node -e 'const c=require("node:crypto");let p="";process.stdin.on("data",d=>p+=d).on("end",()=>{const s=c.randomBytes(16);console.log("scrypt:"+s.toString("base64url")+":"+c.scryptSync(p,s,64).toString("base64url"))})'
unset OPS_PASSWORD
```

```bash
pnpm install --frozen-lockfile
pnpm dev --hostname 127.0.0.1
```

后台读取爬虫写入的 `ops.round`、`ops.run`，以及来源快照、`hot_topic`、修复和对话记录。使用看板前，先让爬虫连接自己的数据库运行并产生记录。

## 采集存储

在“概况”点击“采集存储”进入状态页。覆盖率以最近一轮已结束且有运行记录的启用源为准。展开数字可查看哪些源缺少榜单、超过 90 分钟没有更新、采集时间在未来、没有历史入库记录或入库进度落后。进度落后表示历史已处理的源表行号小于最新榜单的行号。迟到的快照可能让进度前移，同时保留原有最新榜单。

压缩日包统计最近 30 个完整 UTC 日。间隔按所有来源中最新的归档日期与 UTC 昨天的差值计算。设置保留期后，存在间隔可能是正常的。校验数依据已存的 SHA-256 和校验时间。刷新页面不会下载或解压原文。待封存数按来源和已结束的 UTC 日期统计，包含 30 天以前的待办，排除尚未结束的 UTC 当天。曾经失败且尚未封存的日包计入待重试，包括仍在等待下次执行的任务。

向量队列排除已完成和跳过的任务。“已可执行”合计已到执行时间的待生成和待重试任务，“超时未释放”是处理中的一部分。

“处理标题”统计新增和更新的合计次数。爬虫写入对应的 `rank_store.etl_round` 后，概况和轮次详情会分别显示新增标题、更新标题、快照数和清洗失败的源数。旧轮次沿用原有合计。

把下面的角色替换为自己的只读账号，只对已安装的表执行授权。缺表、迁移未完成或权限不足仅影响对应统计。监控无需读取榜单内容、压缩原文、任务输入和凭据。

```sql
GRANT USAGE ON SCHEMA rank_store TO hottoday_readonly;
GRANT SELECT (source, source_row_id, captured_at) ON rank_store.current_board TO hottoday_readonly;
GRANT SELECT (source, source_row_id, captured_at) ON rank_store.history_cursor TO hottoday_readonly;
GRANT SELECT (round_at, inserted_titles, updated_titles, captures, failed_sources) ON rank_store.etl_round TO hottoday_readonly;
GRANT SELECT (day_utc, row_count, raw_bytes, compressed_bytes, checksum, verified_at) ON rank_store.raw_day TO hottoday_readonly;
GRANT SELECT (day_utc, attempts) ON rank_store.raw_pending TO hottoday_readonly;
GRANT SELECT (status, next_attempt_at, lease_until) ON rank_store.embedding_job TO hottoday_readonly;
```

## 数据库容量

在“概况”点击“数据库容量”打开 `/status#capacity`。独立的每日采样器默认关闭。用 `python -m etl.capacity` 预览，完成[本地迁移与最小授权](../docs/capacity.md)后再加 `--apply` 写入。7 天和 30 天的日均净变化分别需要连续 8 和 31 条每日记录。只有核对过数据库主机上的挂载点才应指定 `--db-mount`，预测按整盘的实际可用空间变化计算。

## 运行环境集成

- **配置读取**：在 `hottoday-spider` 容器中运行 `task.py --config`。源文件从 `HOTTODAY_DIR` 读取，源码查看器会遮盖嵌入的凭据。
- **管理操作**：批准、驳回、撤销、对话和修复设置通过容器里的 `repair.py` 执行。后台进程所属用户需要对应的 Docker 权限，不会通过数据库只读账号直接应用这些改动。
- **模型密钥**：模型设置保存在 `ops.setting`；保存密钥时写入爬虫本地 `.env` 的 `HOT_REPAIR_KEY`，不写入数据库。填写密钥前，先设置自己的接口地址和模型。
- **服务状态**：按需检查 PostgreSQL、Redis INFO 和代理池统计接口；根据部署填写 `REDIS_URL` 与 `SUBPOOL_STATS`。
- **代理配置**：从 `SUBPOOL_CONF` 读取可编辑设置与订阅。保存需要相应文件权限，以及重启 `subpool` systemd 服务的权限。登录后的管理员能看到完整订阅 URL，包括其中的 token。
- **沙箱**：AI 分析使用低权限账号和操作系统层面的网络隔离。启用浏览器或外部程序工具前，需要按 `repair.py` 的说明配置防火墙和沙箱代理，修复程序会检查隔离是否生效。

## 源列表与实时更新

- 源详情的运行记录每页 24 轮，可在表头直接跳页。旧链接 `?runs=192` 会打开包含第 192 条记录的第 8 页。
- 配置页按源标识排序，每页 20 个。搜索先匹配目录名，再读取当前页的配置。点击「查看使用代理的源」才会汇总所有源。只有「AI 修复」配置页需要查询模型列表。
- 在「AI 助手」的新对话中搜索源，或从源详情点击「交给 AI 助手」，再选诊断、修复或优化。选定后，整段对话只处理这个源，改动仍需人工确认。要处理另一个源，请新建对话。未选源时仍可自由提问或添加源。
- 概况、源列表和源详情通过登录后的 `/api/source-events` 接收变更通知。服务端每 3 秒检查运行和修复进度，同一进程的标签页共享检查结果。浏览器只在状态变化时更新页面数据，隐藏标签页会暂停连接。连接失败时每 30 秒检查一次。

发布时先更新爬虫容器可见的 `task.py`、`plugins.py` 和 `repair.py`，再构建并重启后台。无需修改数据库表。反向代理需允许事件流，关闭该路径的响应缓冲和缓存，读取超时应大于 15 秒的心跳间隔。服务端已发送 `X-Accel-Buffering: no`。

## 认证与反向代理

账号由 `AUTH_USER`、`AUTH_PASSWORD_HASH` 和 `AUTH_SECRET` 配置，没有注册入口。中间件、后台页面和数据库查询都会检查登录；修改密码摘要或会话密钥会使已有会话失效。

登录需要五位图片验证码，不区分大小写、五分钟有效，每次尝试后都会消耗。浏览器只收到 PNG 与不透明的 HttpOnly Cookie，答案摘要保存在服务端内存。图片由 `svg-captcha`、`sharp` 和仓库中 OFL 许可的字体绘制。每个 IP 五分钟最多换图 30 次，验证码失败也会计入登录失败次数。

当前验证码状态存储使用单进程；运行多个实例前需要迁到共享存储。服务重启后，尚未提交的验证码会失效。

使用 HTTPS 反向代理，Next.js 只监听本机。限流信任 `CF-Connecting-IP`，反向代理必须确认访客地址并覆盖该请求头，例如 `proxy_set_header CF-Connecting-IP $remote_addr;`。在 Cloudflare 后部署时，先配置可信 Cloudflare 网段与 `real_ip_header CF-Connecting-IP`；real-IP 模块本身不会覆盖转发头。

## 生产运行与检查

```bash
pnpm build
pnpm start --hostname 127.0.0.1 --port 3210
```

让进程管理器或 `hottoday-ops` systemd 服务在本目录运行，并将自己的域名（例如 `ops.example.com`）反代到本机监听端口。代码变化后先构建，再重启服务。爬虫镜像不包含 `ops/`。

```bash
pnpm test:auth
pnpm test:storage
pnpm test:sources
pnpm typecheck
pnpm lint
```

使用虚构数据生成文档截图的方法见 [docs/examples](../docs/examples/README.md)。

## 采集中心

先按[内部采集服务](../docs/content-service.md)启动 API 和 worker。在后台服务器的 `.env.local` 中设置 `HOTDAY_API_URL`、`HOTDAY_READ_TOKEN` 和 `HOTDAY_WRITE_TOKEN`，再重启后台。地址使用同机的 `http://127.0.0.1:7547`，跨机用受控的 HTTPS 地址。三项都只在服务端使用，勿添加 `NEXT_PUBLIC_` 前缀。

登录后打开 `/collection`，可查启用情况、上次成功时间、每日质量和失败记录。选择一个来源后可立即采集、修改或恢复间隔、重试有可用地址的失败详情、查看正文和最近 10 个版本。采集中心展示索引字段或入库记录，不保留整个原站网页。点击内部来源的 AI 助手会预填最近几次运行的诊断信息，需手动发送。现有热榜修复仍走原来的审核流程。

列表和详情均显示近 24 小时与 7 天的批量运行成功率，括号中是成功次数和样本总数。详情区分列表、正文、摘要、受限内容和日期过旧。展开运行历史的请求明细可核查实际客户端、请求头类别、出口、重试和耗时。网络设置下方显示近 7 天直连与代理的实际响应表现。[统计口径](../docs/content-service.md)包含各来源的发布日期复查阈值。

来源详情中的「采集网络」可以单独调整客户端、网络出口、超时和重试，也可以恢复默认。对照测试每组仅取一次样本，结果自动刷新，不写入榜单和文章。专用插件保留原客户端，页面会标明仅测试公开首页。部署前请执行[采集服务迁移并配置代理](../docs/content-service.md#单独设置一个来源的采集网络)。
