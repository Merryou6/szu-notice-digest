# gongwentong (minimal)

深圳大学公文通**极简单文件版**无状态日报（全部逻辑就在 [gongwentong.py](gongwentong.py) 一个文件里，100% 兼容原 `.env`）。

保留的核心能力：
- 抓 `infolist.asp` 列表页 + 页头「共 N 条」硬核对账（防静默漏报）
- 个人画像筛选（`GWT_USER_PROFILE`）+ URL 子集白名单校验 + 篇数硬上限
- 正文抓取 + 同主机内容图多模态发给 LLM（不支持多模态自动降级纯文本）
- 顶部「⏰ 近期截止 / 重要时间」速览 + HTML 富文本邮件（支持 QQ 邮箱 465 SSL）
- `keepalive --alert-once`：会话失效时优先用 `GWT_CAS_COOKIE`（`CASTGC` + `MULTIFACTOR_BROWSER_FINGERPRINT`）纯 HTTP 自动换新 `ASPSESSIONID*`；CAS 失效或触发 `reAuth` 才发 1 封提醒邮件并暂停，同步新登录态后自动恢复
- [同步深大登录态.command](同步深大登录态.command)：macOS 双击同步脚本（纯 Python 标准库，不依赖 `szu-cli`/Playwright/钥匙串），校验通过后通过 SSH 更新服务器 `.env`

## 用法

```bash
uv sync
cp .env.example .env   # 填 GWT_COOKIE / GWT_LLM_* / GWT_SMTP_* / GWT_USER_PROFILE
uv run python gongwentong.py check --test-delivery
uv run python gongwentong.py daily --no-deliver
uv run python gongwentong.py daily
uv run python gongwentong.py keepalive --alert-once
```
