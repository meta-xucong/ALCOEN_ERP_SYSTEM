# ERP 月度备份清理

VPS 使用北京时间，每月 1 日 03:00 运行一次。任务只轮换 ERP 项目下的 `backups/`，不会创建备份。ERP 的临时下载文件仍由应用清理。

按修改时间保留最近 3 份完整 ZIP 和 5 份部署前数据库快照。有待清理的文件时，脚本会先校验保留的压缩包、附件引用和 SQLite 数据库。数量不足、校验失败、文件发生变化或备份正在下载时，本次清理停止。可用 `journalctl -t alcoen-erp-cleanup` 查看结果。

Git 跟踪的文件、含其他资料的部署目录和手动标记的文件不计入轮换。若要保护某个文件或目录，在同级创建同名并追加 `.keep` 的空文件。恢复服务器时，需一并恢复本机的保护标记。

## 配置

在 VPS 上从项目根目录以 root 身份执行。先核对现有配置和本机保护标记，再安装脚本并预览。脚本默认只列出清理计划。

```sh
install -d -m 0755 /opt/alcoen-erp/scripts
install -m 0700 ops/erp_monthly_cleanup.py /opt/alcoen-erp/scripts/erp_monthly_cleanup.py
/usr/bin/python3 -I -B /opt/alcoen-erp/scripts/erp_monthly_cleanup.py
```

确认预览范围、系统时区及 crond 状态后安装定时配置。定时任务使用 `--apply`，删除的历史版本无法单独恢复。

```sh
install -m 0644 ops/cron.d/alcoen-erp-cleanup /etc/cron.d/alcoen-erp-cleanup
systemctl is-active crond
```

运行隔离测试可使用 `python3 -m unittest discover -s tests -p test_monthly_backup_cleanup.py`。
