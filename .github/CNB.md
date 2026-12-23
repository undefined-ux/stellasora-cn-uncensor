# 从 CNB 拉取 GitHub Release

GitHub 的 `Sync Code to CNB` 继续把 `master` 镜像到 CNB。补丁或辅助工具（iOS / Windows / Android）发布后，GitHub 向 CNB 的 `master` 发送 `api_trigger_sync_release` 事件。GitHub 上的触发任务成功表示请求已提交，下载和发布结果请看 CNB 的 `sync-github-release` 流水线。

## 启用和试跑

1. 确认 GitHub Secrets 中的 `CNB_TOKEN` 能推送镜像代码和触发 CNB 构建。若 `build/start` 返回 403，检查令牌的 `repo-cnb-trigger:rw` 权限和持有人在目标仓库的构建权限。CNB 流水线使用平台自带的临时令牌，执行身份需要能发布 Release 和强制推送 `patch` 分支。
2. 在 CNB 的 `master` 确认已有 [`.cnb.yml`](../.cnb.yml) 和配套脚本。在 CNB 手动触发 `web_trigger`，设置 `SYNC_DRY_RUN=true` 和 `SYNC_KIND=ios`，下载并校验工具包。日志会显示每个附件的下载速度。试跑跳过 Git 推送和 Release 写入。
3. 测试三端补丁时，设置 `SYNC_DRY_RUN=true` 和 `SYNC_TAG=patch-YYYYMMDDHHMM`，替换为已发布的标签。也可以明确指定旧标签 `latest`。取消试跑参数后，手动同步旧版本会替换线上 `patch` 分支。

## 日常同步和恢复

- 补丁发布后自动触发。CNB 每小时第 23 分钟也会检查一次最新的时间戳补丁。只要版本和附件大小匹配，就跳过大文件下载。自动同步忽略草稿、预发布和旧标签 `latest`。
- GitHub 的 `Trigger CNB Patch Sync` 支持手动重传。留空 `release_tag` 恢复最新补丁，指定旧标签进行回滚。定时任务会保留手动回滚，直到发布更新的补丁。
- 辅助工具（`ios-mitm`、`windows-helper`、`android-helper`）仅更新同名 Release，不更新补丁分支。定时任务也会核对这三个默认标签的发布说明和附件大小。如需立即重试，在 CNB 手动设置 `SYNC_KIND=ios`、`SYNC_KIND=windows` 或 `SYNC_KIND=android`。自定义标签通过 `SYNC_TAG` 指定，不参与定时核对。
- GitHub 触发时沿用仓库变量 `CNB_RELEASE_TARGET`。CNB 手动和定时任务默认以 `master` 为 Release 目标，需要其他分支时在 CNB 配置 `SYNC_TARGET`。
- 同步步骤从 CNB 密钥仓库 `undefined-ux/secrets` 的 `main` 分支导入 `stellasora-cn-uncensor-env.yml`。文件中需要有 `GITHUB_READ_TOKEN`，只需授予目标 GitHub 仓库的 Contents 读取权限。令牌只用于查询 Release 列表，下载公开附件时不携带。
- 运行日志应显示 `GitHub Releases API: authenticated`。如果导入失败，检查[密钥仓库的引用权限](https://docs.cnb.cool/zh/repo/secret.html)，包括触发用户、仓库、分支和事件范围。若 GitHub 返回 403 或 429，查看日志中的剩余配额和重试时间。

参阅 CNB 的[触发规则](https://docs.cnb.cool/zh/build/trigger-rule.html)、[定时任务](https://docs.cnb.cool/zh/build/crontab.html)和[临时令牌权限](https://docs.cnb.cool/zh/build/build-in-env.html)。
