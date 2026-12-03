# slidex SQLite 数据库同步

## 速读（当前有效 · 维护于 2026-12-03）

- `mesh-huawei` 通过独立的 `slidex-database-sync.timer` 每小时 :15 运行
  `slidex.scripts.sync_databases`，将已存在的 `training.db` 与
  `image_memory.db` 用 SQLite 在线 backup API 生成一致快照，上传到
  MangoDrive `/backups/slidex/databases/dbsync-*`。
- 上传后逐文件回读并校验大小、SHA-256；manifest 完整且远端可回读后，才按
  一天宽限和 manifest 时间清理旧的同步目录。失败保留源库和旧快照，不裸复制
  WAL/SHM 文件。

## 配置

服务复用 `/etc/slidex-captcha.env`：

```dotenv
SLIDEX_DATABASE_SYNC_REMOTE_PREFIX=/backups/slidex/databases
SLIDEX_TRAINING_UPLOAD_URL=http://10.144.144.3:5244
SLIDEX_TRAINING_UPLOAD_USER=app-slidex
SLIDEX_TRAINING_UPLOAD_PASS_FILE=/root/.slidex/mango-drive-app.pass
```

密码只放在服务器 root 可读的 0600 文件中，不写入仓库或普通日志：

```bash
install -d -m 700 /root/.slidex
install -m 600 /path/from/secret-store/mango-drive-app.pass \
  /root/.slidex/mango-drive-app.pass
```

`image_memory.db` 在首次成功记忆写入时惰性创建；训练采集关闭时可能没有
`training.db`。同步器允许只备份已存在的库，但两个库都不存在会明确失败，避免
产生空备份。训练目录路径和同步器都展开 `~`，保证 `SLIDEX_TRAINING_DIR`
自定义路径一致。

## 部署与验收

发布脚本默认目标为 `mesh-huawei`，安装并 restart 数据库同步 timer；应用发布
不强制立即上传数据库，timer 会按时重试。

```bash
SLIDEX_DEPLOY_REMOTE=mesh-huawei ./deploy/deploy.sh
ssh huawei-vps 'systemctl start slidex-database-sync.service'
ssh huawei-vps 'journalctl -u slidex-database-sync.service -n 30 --no-pager'
ssh huawei-vps 'systemctl is-enabled --quiet slidex-database-sync.timer && \
  systemctl is-active --quiet slidex-database-sync.timer'
```

成功日志包含 `snapshot_id`、每个数据库的字节数/SHA-256 和 `retired_snapshots`。
生产复核必须从 MangoDrive 读取该 manifest 和两份数据库，重新比较 SHA-256，
再对临时下载文件运行 `PRAGMA integrity_check`。远端同步目录应只剩一组有效
`dbsync-*` 快照；其他目录不属于同步器清理范围。

## 失败与回滚

- 目录创建、上传、远端回读、manifest 校验或删除确认失败：服务返回非零，源库
  不动，已存在的有效快照保留；可直接等待下一轮 timer 重试。
- 同一主机的同步由 `~/.slidex/database-sync.lock` 串行化；远端按 manifest
  `created_at` 保护较新的快照，旧进程不能删除更新副本。
- 半成品 `dbsync-*` 目录无有效 manifest 时，只在目录时间超过一天后清理；未知
  命名或非同步目录永远跳过。
- 应用 wheel 回滚使用现有 `deploy/` 版本快照流程；数据库源库不回写、不删除，
  如需恢复应先下载并独立执行 SQLite 完整性校验。
