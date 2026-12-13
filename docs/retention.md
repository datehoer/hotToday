# 按来源、按 UTC 日清理重复明细

`python -m etl.retention run` 默认只预览。采集、清洗、封存和后台页面都不会调用它。仓库没有安装定时任务，也没有通过环境变量启用删除的开关。**未确认保留期、旧表读者或异地恢复结果时，继续保留全部原始行和索引。**

只处理一张来源表中已经完整封存、可恢复的旧快照。保留 `hot_topic`、向量、所有索引、榜单历史、日包和最新榜单。删除后 PostgreSQL 可重用空页，磁盘可用空间未必马上增加。

## 先做只读预览

从项目根目录运行。下方是隔离演练用的示例范围，14 天只用于演示。每次都要明确填写实际保留天数。开始和结束日期都包含在内，单日就将两者设为同一天。每次只接受一个来源和连续 1 至 31 个 UTC 日。范围必须全部早于保留窗口。今天和最近至少 7 个完整 UTC 日始终保留。

```sh
set -- --source douban_movie --start 2025-01-01 --end 2025-01-03 --retain-days 14
python -m etl.retention run "$@" --max-days 3
```

`preview-without-proof` 表示只检查了本库条件，尚未验证备份和审批。脚本通过 `config.py` 连接。下面跨主机执行的步骤要在各自终端重新设置相同的 `set --` 参数，并分别核实 Python 与 psql 的目标。

## 从异地备份生成可复核的清单

1. 核对来源表读者。记录网站回退、运维的按行号查询、修复、清洗、历史导出及库外脚本需要保留的日期。由负责人确认读者已兼容、保留天数和获批日期范围，保存审批记录号。另记录能追溯到异地加密备份对象及其校验值的备份编号。两个编号都用字母或数字开头，只含字母、数字、点、下划线、短横线或斜线。
2. 在**待维护库**只读查询目标身份，分别填入 `TARGET_CLUSTER` 和 `TARGET_DATABASE`。两端验证账号需能执行 `pg_control_system()`。只给专用维护账号必要的读写及加锁权限。采集账号无需来源表的 DELETE 权限。

   ```sql
   SELECT system_identifier::text, current_database() FROM pg_control_system();
   ```

3. 在隔离环境按原备份流程校验并解密异地 `pg_dump`，恢复到**另外初始化的 PostgreSQL 集群**中的空库。恢复前确认目标、扩展和磁盘余量。下例适用于自定义格式的导出。纯 SQL 导出改用 `psql -X -v ON_ERROR_STOP=1 -d "$RECOVERY_DSN" -f "$RESTORED_DUMP"`。使用受控凭据，不在命令行或日志暴露密码。

   ```sh
   pg_restore --exit-on-error --no-owner --no-acl --dbname "$RECOVERY_DSN" "$RESTORED_DUMP"
   ```

4. 让隔离环境的 `config.py` 指向恢复库。对相同的来源、日期和保留期执行只读核验。恢复库与目标库的 PostgreSQL 系统编号相同时会拒绝生成。程序在同一只读快照内读取旧来源表。新版备份若有日包，先解压校验并按原始行号合并，冲突即停止。按 UTC 天重新编码行号、采集秒数和 JSONB 文本，清单只写各日行数、SHA-256 和审批信息。空日没有授权。

   ```sh
   set -- --source douban_movie --start 2025-01-01 --end 2025-01-03 --retain-days 14
   python -m etl.retention prove "$@" \
     --target-cluster "$TARGET_CLUSTER" --target-database "$TARGET_DATABASE" \
     --backup-id "$BACKUP_ID" --consumer-review "$REVIEW_ID" > coverage.json
   ```

5. 独立审核人从审批记录及异地备份台账核对清单，确认备份位置、可恢复性、读者清单、保留期和目标身份，再用专用 OpenSSH 私钥签名。私钥留在审核端。**不同集群编号无法证明地理位置，也无法证明审批已发生**。签名人负责查证这两点。维护端只能读取由管理员预先部署的可信公钥文件，不能接受随清单传来的公钥或自行替换信任文件。清单和签名分别为 `coverage.json`、`coverage.json.sig`。更改任何字节都需要重签。

   ```sh
   ssh-keygen -Y sign -f "$APPROVER_KEY" -n hotday-retention-v1 coverage.json
   ```

   可信文件使用 OpenSSH allowed_signers 格式。管理员可从独立核对过指纹的公钥生成该文件。

   ```sh
   printf 'hotday-retention namespaces="hotday-retention-v1" %s\n' "$(cat "$APPROVER_PUBLIC_KEY")" > allowed_signers
   ```

## 验证后分批运行

维护环境需要项目依赖和支持 `ssh-keygen -Y verify` 的 OpenSSH。签名验证工具缺失会停止执行。保持密钥、备份及清单在仓库外。先用相同参数在**目标库**验证签名并预览。

```sh
set -- --source douban_movie --start 2025-01-01 --end 2025-01-03 --retain-days 14 \
  --proof /secure/review/coverage.json --allowed-signers /etc/hotday/allowed_signers
python -m etl.retention run "$@" --max-days 3
```

只有演练或经批准的维护窗口才执行下一条。独立调度器可以重复调用同一命令，每次从最早仍有明细的日期继续。退出非零时先停止重试并检查最后一条 `checking` 日志。签名过期需从备份重新核验。没有自动扩展日期范围的逻辑。

```sh
python -m etl.retention run "$@" --apply --max-days 1 --pause-ms 500 --max-seconds 20
```

- 默认每次最多处理 1 个非空日期，最多可设为 12。多日之间默认暂停 250 毫秒，可设为 0 至 10000 毫秒。等待期间不持有事务锁。
- 维护预算默认为 20 秒，可设为 1 至 120 秒。预算从验签后开始计时。每条 SQL 限时 5 秒。开始下一天前检查预算，当天提交前再次检查。超过预算的未提交事务回滚。已开始的语句和回滚本身仍可能耗时。
- 证明自生成起 24 小时有效。目标库按自身时钟检查未来时间及过期时间，逐日执行前和提交前都复核。来源、范围、保留天数、目标集群及库名必须完全匹配。重新锁定日包，将其行数、摘要与恢复结果对照，再解压校验，逐行核对在库内容。迟到行、待重新封存日期、内容变化、历史或检查点缺失都会阻止清理。重新封存后，旧清单无法覆盖新内容。
- 每日一个事务。清洗与封存共用来源锁。清理以 `NOWAIT` 获取来源表的 `SHARE ROW EXCLUSIVE` 锁。已有写入时本次放弃，持锁期间新写入可能短暂等待。安排在低峰期。最大行号和最新采集时间所在日期都受保护，最新榜单必须非空且与来源表一致。额外业务列、非空来源向量、依赖或超出单日 10000 行及 64 MiB 限制也会阻止删除。
- 每日提交后才打印 `applied`。遇错、中断或超时，先前已提交的日期保持不变。重复执行会跳过已清空的日期。检查原表、日包、数据库写入延迟与 WAL 后再继续。

## 停止和恢复

先停维护调度，撤下该范围的清单，避免恢复的行在下轮再次被清理。对每个需要回退的日期逐一检查、预览、补回并复查。最后一次预览应显示 0 条待恢复。恢复只插入缺失的原行号，不覆盖冲突行，不回拨序列。若本库日包损坏，停止操作，使用已验证的异地备份在隔离库恢复并核对后再处理。

```sh
python -m etl.storage verify --source douban_movie --day "$DAY"
python -m etl.storage restore --source douban_movie --day "$DAY"
python -m etl.storage restore --source douban_movie --day "$DAY" --apply
python -m etl.storage restore --source douban_movie --day "$DAY"
```

[旧的单日人工命令](rank-storage.md#旧明细清理和恢复) `etl.storage compact` 仍保留。该命令不验证签名清单，不得接入自动调度。数据库账号本身的权限与可信密钥配置仍需独立控制。

## 本地回归

未设置连接时只运行离线用例。设置 `HOT_STORE_TEST_DSN` 后使用本地一次性 PostgreSQL 16、pgvector、账号 `lab` 和空库 `storetest`。另设 `HOT_RESTORE_TEST_DSN` 并让同版本 `pg_dump` 与 `pg_restore` 在 PATH 中可用，可执行旧表导出、异集群恢复、签名、清理和逐行回退演练。两个连接都只接受专用本机 Unix socket。测试创建并移除自己的随机数据库和临时密钥。

```sh
export HOT_STORE_TEST_DSN="host=/path/to/lab-a port=56478 user=lab dbname=storetest"
export HOT_RESTORE_TEST_DSN="host=/path/to/lab-b port=56479 user=lab dbname=restoretest"
python -m unittest discover -s tests -p 'test_retention*.py' -v
```
