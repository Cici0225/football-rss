# 足球中文 RSS

把虎扑、懂球帝和 BBC / Sky Sports / The Guardian / ESPN 的足球新闻汇总成中文 RSS，
**屏蔽中国足球**（中超、国足、中国足协、各中超球队等），标题去重，
英文标题与摘要自动翻译成中文，按联赛/赛事分类成 11 个订阅源。
GitHub Actions 全天每 3 小时一次（北京时间 07/10/13/16/19/22/01/04 点） 自动更新并提交。

## 订阅源（feeds/）

| 文件 | 分类 | 文件 | 分类 |
|---|---|---|---|
| `all.xml` | 全部 | `european.xml` | 欧战（欧冠/欧联/欧协联） |
| `premier-league.xml` | 英超 | `euro.xml` | 欧洲杯 |
| `la-liga.xml` | 西甲 | `world-cup.xml` | 世界杯 |
| `serie-a.xml` | 意甲 | `transfers.xml` | 转会 |
| `bundesliga.xml` | 德甲 | `matches.xml` | 比赛 |
| `ligue-1.xml` | 法甲 | `football.opml` | OPML（一键导入全部） |

一条新闻可同时进入多个分类（如英超转会同时进「英超」和「转会」），「全部」包含所有新闻。
`feeds/stats.json` 记录最近一次运行各源抓取数、屏蔽/去重数和各分类条数。

订阅地址（把 `OWNER/REPO` 换成你的仓库）：
`https://raw.githubusercontent.com/OWNER/REPO/main/feeds/all.xml`
也可以开启 GitHub Pages 后用 Pages 地址订阅（Content-Type 更标准）。

## 数据源

- **虎扑**（RSSHub 分类源）：`/hupu/soccer`、`/hupu/all/soccer`
- **懂球帝**（RSSHub 分类 tab）：头条、国际、英超、西甲、意甲、德甲（不抓中超 tab）；
  RSSHub 不可用时自动直连懂球帝公开 JSON 接口兜底
- **BBC Sport** Football、**Sky Sports** Football + Premier League、
  **The Guardian** Football、**ESPN** Soccer（英文，自动翻译）

RSSHub 默认依次尝试公共实例 `rsshub.rssforever.com`、`rsshub.app`（官方实例在部分网络下返回 403）。
自建 RSSHub 时设置环境变量 `RSSHUB_BASE=https://你的实例` 即可。

## 翻译

1. **DeepL（可选）**：设置环境变量 `DEEPL_API_KEY` 后优先使用。
   Key 只从环境变量 / GitHub Secrets 读取，**不要写进代码或提交到仓库**。
2. **MyMemory 免费 API（默认，无需 Key）**：匿名额度按 IP 计、较小；
   在仓库 Settings → Secrets and variables → Actions → Variables 里设置
   `MYMEMORY_EMAIL` 为你自己的邮箱，可大幅提高免费额度。
3. 译文缓存在 `cache/translations.json` 并随仓库提交，之后只翻译新条目；
   额度耗尽时保留英文原文（摘要里附原标题），下轮自动重试，不会中断生成。

## 本地运行

仅用 Python 3 标准库，无第三方依赖：

```bash
python3 generate.py
```

可选环境变量：`RSSHUB_BASE`、`FEED_BASE_URL`（OPML 订阅地址前缀）、
`MAX_TRANSLATE_CALLS`（单轮翻译请求上限，默认 300，先译标题再译摘要）、
`DEEPL_API_KEY` / `DEEPL_API_URL` / `MYMEMORY_EMAIL`。

## 自动更新

`.github/workflows/update.yml`：全天每 3 小时一次（北京时间 07/10/13/16/19/22/01/04 点）
（cron UTC `0 2,5,8,11,14,17,20,23 * * *`）运行生成脚本，有变化时自动提交 `feeds/` 与翻译缓存；
也可在 Actions 页面手动触发（workflow_dispatch）。
