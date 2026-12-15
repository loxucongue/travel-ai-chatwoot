# 1.0 留资提醒修复 · 2026-12-15

生产运行提交 e0a9b040f34e9e5ac26c7154c61d1fa3b666a859，分支 codex/contact-close-1215。仅更新 live worker 使用的 live_reply、advisor_assignment、notification_dispatch 和 contact_close。API、演练、静态目录和十条线路未切换。未合并主干。

16:52 验收通过。标签变更时间必须晚于待办创建，覆盖 12 月 8 日 16:28 起的未认领 contact 和 contact_image。15 条有操作证据，7 条加标签早于提醒，8 条较晚。43 条其他未认领留资保留，未修改历史提醒或重发客户消息。上线前后临时登录账号已禁用。公网十线路预览和哈尔滨 61 图哈希通过。证据在服务器 backups/contact-e0a9b040 及 releases/contact-public-20261215，限权快照不入库。回退只还原目标程序文件并交接进程，任务按审计逐条复核，禁止覆盖业务库。

## 后续发布限制

本次原进程排空和备用进程退出分别等待数分钟，备用进程停止超时。期间本地无新增 webhook 记录。context-budget-20261126/publish.py 的 handoff 及其调用者（包括本次 publish_contact.py）缺少后台报表排空和调度空窗检查，不得直接复用本次单次脚本。下次切换前需隔离报表任务或可取消其只读扫描，验证备用进程不启动长报表、锁交接间隔和 systemd Result，超时不得作为无缝交接通过。另有既有 Chatwoot 标签写入 422，未纳入本次修复。
