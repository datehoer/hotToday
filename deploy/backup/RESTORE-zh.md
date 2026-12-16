# HotDay v2 恢复入口

数据库目录名为 hotday-日期时间Z，时间按 UTC。另一个带 -site 后缀的归档包含两个项目的源码快照、配置、服务和 Redis 目录。它可能包含敏感配置，请在受控环境处理。READBACK.json 表示已逐卷回读，RESTORED.json 才说明执行过隔离整库演练。不要把上传中的目录当作成功备份。

1. 在独立的恢复电脑上准备空目录。取回本次 manifest.json 和全部同名 .aes 分卷。另从独立私有密钥目录取回 recovery-v2.pem 和对应的归档名.wrap。解锁文件 recovery-v2.pass 在受控本机 ~/.local/share/hotday-keys/，需要另外离线保管，未上传 Drive。核对发行版工具的可信来源，避免直接执行被替换的云端脚本。
2. 安装 Python 3.12、cryptography、psycopg2-binary、zstandard。使用 PostgreSQL 16 客户端、全新本地 PostgreSQL 16 实例、pgvector 0.8.6 及 pg_trgm。先确定目标为空且与生产隔离，禁用网络、定时器与投递任务，确保足够的磁盘空间。
3. 以仅本人可读权限恢复。示例中的路径与归档名请替换为实际值。

```sh
umask 077
python3 restore.py "$ARCHIVE_DIR" "$KEY_DIR/recovery-v2.pem" "$PASS_FILE" "$KEY_DIR/$ARCHIVE_ID.wrap" "$LAB_DIR/hotday.dump"
pg_restore -l "$LAB_DIR/hotday.dump"
```

4. 在隔离实例上使用独占 Unix 套接字、端口 58642、用户 lab。实例配置 listen_addresses 为空。不要使用生产连接。以下命令只适用于全新隔离库。

```sh
export PGHOST="$LAB_SOCKET" PGPORT=58642 PGUSER=lab
createdb -T template0 hotday_lab
pg_restore --exit-on-error --no-owner --no-acl -d hotday_lab "$LAB_DIR/hotday.dump"
psql -X -v ON_ERROR_STOP=1 -d hotday_lab -c ANALYZE
python3 verify.py "$ARCHIVE_DIR/manifest.json" "$LAB_SOCKET"
```

校验程序会在隔离库按真实索引校正窗口登记编号，检查行数、索引、文章、数据集、历史榜单、日包和向量检索。通过后记录报告，关闭并清理演练环境。定时演练用独立 lab.py 调用相同工具。

5. 对 -site 包执行相同的解密流程，输出选用全新 site.tar.gz 文件。先用 tar -tzf 检查目录，不要直接覆盖生产路径。核对 versions.json 和两个源码包中的提交版本。redis.json 只含 card_table 和 agent:query:sources 的值以及当时剩余毫秒数。null 表示当时没有此键。恢复时先比对现有值，过期配置不得复活。配置文件需要检查路径、密钥轮换和适用范围。
6. 数据库内容恢复与生产切换应分别验收。本演练跳过旧角色、属主及 ACL。正式恢复时按角色清单重建必要的用户、授权与凭据，核实新集群编号、数据盘、账号、Redis、扩展、采集与搜索。重新绑定备份读者和窗口定时器后再切流。不要复制旧集群编号来绕过检查。未归档第三方原文链接指向的全部外部文件，也未备份其他项目数据库。

密钥损坏、缺卷、摘要或表清单不一致时停止使用该快照并切回较早的已验证版本。不要删除故障归档或上一次通过演练的版本。
