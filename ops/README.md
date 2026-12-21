# ERP 备份运维

## 大文件下载

[下载配置片段](nginx/erp-backup-download.conf)仅匹配 `/backup/download`。请求仍由 ERP 校验登录状态和备份权限。Nginx 可将每次响应临时写入磁盘，最多 4096 MiB，让同步的 Gunicorn 进程尽早完成发送。客户端可继续下载。临时文件随请求结束清理，不计入月度保留份数。

每个站点同时允许一个下载请求。遇到 HTTP 429 时，等前一次下载结束后重试。部署前确认 ERP 临时 ZIP 和 Nginx 临时文件所在分区都有足够空间。备份接近 4096 MiB 时应重新评估缓冲上限，慢速下载仍可能触发后端超时。

### 部署和验证

1. 先备份现有站点配置。用 `nginx -T` 检查 `http` 中是否已有 `limit_conn_zone $server_name zone=perserver:10m;`。仅在缺少同名区域时定义一次。
2. 在每个提供 ERP 的 HTTPS `server` 中放入上述片段，保留原有的 `location /`。如果已存在 `location = /backup/download`，核对或替换原块，避免重复定义。后端地址默认是 `127.0.0.1:8080`。
3. 执行 `nginx -t && nginx -s reload`。如果验证失败，恢复站点配置并再次检查后重载。无需重启 ERP。
4. 确认未登录访问会跳转到登录页。用有备份权限的账号限速下载，使总时间超过 120 秒。核对文件大小与响应头 `Content-Length` 一致，再运行 `unzip -t "下载的备份.zip"` 检查完整性。

## 月度备份清理

VPS 使用北京时间，每月 1 日 03:00 运行一次。任务只轮换 ERP 项目下的 `backups/`，不会创建备份。ERP 的临时下载文件仍由应用清理。

按修改时间保留最近 3 份完整 ZIP 和 5 份部署前数据库快照。有待清理的文件时，脚本会先校验保留的压缩包、附件引用和 SQLite 数据库。数量不足、校验失败、文件发生变化或备份正在下载时，本次清理停止。可用 `journalctl -t alcoen-erp-cleanup` 查看结果。

Git 跟踪的文件、含其他资料的部署目录和手动标记的文件不计入轮换。若要保护某个文件或目录，在同级创建同名并追加 `.keep` 的空文件。恢复服务器时，需一并恢复本机的保护标记。

### 清理任务配置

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
