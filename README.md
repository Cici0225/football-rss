# 足球中文 RSS + 数据文件

把虎扑、懂球帝和 BBC / Sky Sports / The Guardian / ESPN 的足球新闻汇总成中文 RSS，
**屏蔽中国足球**（中超、国足、中国足协、各中超球队等），标题去重，
英文标题、摘要与**正文全文**自动翻译成中文，按联赛/赛事分类成 11 个订阅源。
同时生成按联赛分的 JSON 数据文件：赛程比分、积分榜、球员数据（射手/助攻榜）、
本轮进球集锦（B站官方视频 + 进球明细）、比赛详情，供 Pilift 等应用直接拉取解析。

与足球信息站空间保持一致：同一套来源、分类、屏蔽规则、正文抽取与翻译口径。
空间每轮刷新/预加载时更新它自己的 RSS；本仓库由 GitHub Actions
全天每 3 小时一次（北京时间 07/10/13/16/19/22/01/04 点）运行生成器同步更新并提交。

## 新闻 RSS（feeds/，完整中文正文）

| 文件 | 分类 | 文件 | 分类 |
|---|---|---|---|
| `all.xml` | 全部 | `european.xml` | 欧战（欧冠/欧联/欧协联） |
| `premier-league.xml` | 英超 | `euro.xml` | 欧洲杯 |
| `la-liga.xml` | 西甲 | `world-cup.xml` | 世界杯 |
| `serie-a.xml` | 意甲 | `transfers.xml` | 转会 |
| `bundesliga.xml` | 德甲 | `matches.xml` | 比赛 |
| `ligue-1.xml` | 法甲 | `football.opml` | OPML（一键导入全部） |

每条新闻的 `description` 与 `content:encoded` 都是**完整中文正文**
（抓原文正文后整篇翻译，带首图、原标题、来源），在阅读器里直接读完，
不用跳原网站看英文原文；个别条目正文暂时抓不到时退回中文摘要，下轮自动重试补全文。
一条新闻可同时进入多个分类（如英超转会同时进「英超」和「转会」），「全部」包含所有新闻。
`feeds/stats.json` 记录最近一次运行各源抓取数、屏蔽/去重数、正文全文条数和各分类条数。

订阅地址：
`https://raw.githubusercontent.com/Cici0225/football-rss/main/feeds/all.xml`
（其余分类把 `all.xml` 换成上表文件名；也可以开启 GitHub Pages 后用 Pages 地址订阅。）

## JSON 数据文件（feeds/data/，按联赛分）

入口：`https://raw.githubusercontent.com/Cici0225/football-rss/main/feeds/data/index.json`
（含更新时间、更新频率、新闻源清单、每个联赛的文件路径）。

联赛 slug：`premier-league` 英超、`la-liga` 西甲、`serie-a` 意甲、`bundesliga` 德甲、
`ligue-1` 法甲、`champions-league` 欧冠、`europa-league` 欧联、`euro` 欧洲杯、
`world-cup` 世界杯。每个联赛目录下：

| 文件 | 内容 |
|---|---|
| `fixtures.json` | 赛程比分（昨天到未来 5 天） |
| `standings.json` | 积分榜（杯赛按组） |
| `players.json` | 球员数据：射手榜 / 助攻榜各前 30 |
| `highlights.json` | 本轮进球集锦：B站官方视频 + 本轮进球明细 |
| `matches/<eventId>.json` | 单场比赛详情（进程/技术统计/阵容球员数据等） |

例如英超赛程：
`https://raw.githubusercontent.com/Cici0225/football-rss/main/feeds/data/premier-league/fixtures.json`

所有文件顶层都有 `league`（中文名）、`leagueSlug`、`leagueCode`（ESPN 代码）、
`generatedAt`（ISO 时间）。时间字段均为 ISO 8601（UTC），应用端按本地时区显示。
球队/球员同时给中文名（`nameZh`/`teamZh`/`playerZh`）和英文原名（`*En`），
队标 `logo` 为 ESPN 图片 URL。

### fixtures.json

```json
{ "matches": [ {
  "eventId": "401878737", "kickoff": "2026-12-26T12:30:00Z",
  "state": "post",            // pre 未开始 / in 进行中 / post 已结束
  "statusText": "已结束",
  "home": { "nameZh": "阿斯顿维拉", "nameEn": "Aston Villa", "logo": "https://…", "score": 2 },
  "away": { "nameZh": "利兹联", "nameEn": "Leeds", "logo": "https://…", "score": 0 },
  "detailPath": "data/premier-league/matches/401878737.json"  // 无详情时为 null
} ] }
```

### standings.json

```json
{ "groups": [ { "name": "", "rows": [ {
  "rank": 1, "teamZh": "阿森纳", "teamEn": "Arsenal", "logo": "https://…",
  "played": 16, "wins": 11, "ties": 4, "losses": 1,
  "goalsFor": 28, "goalsAgainst": 14, "goalDiff": 14, "points": 37
} ] } ] }
```

杯赛分组时 `groups[].name` 为「A组」等；联赛为单组、`name` 为空字符串。

### players.json

```json
{ "season": "2026-27 英超",
  "goals":   [ { "rank": 1, "playerZh": "哈兰德", "playerEn": "Erling Haaland",
                 "jersey": "9", "teamZh": "曼城", "teamEn": "Manchester City",
                 "logo": "https://…", "played": 17, "goals": 16, "assists": 3 } ],
  "assists": [ /* 同结构 */ ] }
```

### highlights.json

```json
{ "channelName": "英超联赛（B站官方）",
  "videos": [ {
    "bvid": "BV1…", "title": "【第17轮进球合集】…", "cover": "https://i0.hdslb.com/…",
    "author": "英超联赛", "duration": "08:12", "publishedAt": "2026-12-27T…Z",
    "url": "https://www.bilibili.com/video/BV1…",
    "embedUrl": "https://player.bilibili.com/player.html?bvid=BV1…&page=1&autoplay=0&danmaku=0&high_quality=1"
  } ],
  "round": { "totalGoals": 18, "matches": [ {
    "eventId": "…", "kickoff": "…", "state": "post",
    "homeZh": "曼城", "homeEn": "Man City", "awayZh": "纽卡斯尔", "awayEn": "Newcastle",
    "homeLogo": "https://…", "awayLogo": "https://…", "homeScore": 2, "awayScore": 1,
    "goals": [ { "clock": "17'", "scorerZh": "哈兰德", "scorerEn": "Erling Haaland",
                 "side": "home", "kind": "进球" } ]   // kind: 进球/点球/乌龙球
  } ] } }
```

视频为联赛 B站官方账号（杯赛为版权方/哔哩哔哩足球赛事账号）的集锦，
iOS 端可用 `embedUrl` 在 WKWebView 内直接播放，或用 `bvid` 跳 B站 App。
休赛期联赛 `videos` 可能为空、`round` 显示最近一轮。

### matches/<eventId>.json（比赛详情）

```json
{ "eventId": "…", "kickoff": "…", "state": "post", "statusText": "已结束",
  "venue": "…", "city": "…", "attendance": 42000,
  "home": { "nameZh": "…", "nameEn": "…", "logo": "https://…", "score": 2, "linescores": [1, 1] },
  "away": { /* 同结构 */ },
  "events": [ { "clock": "17'", "type": "进球", "teamZh": "曼城",
                "playersZh": ["哈兰德", "格瓦迪奥尔"], "playersEn": ["…", "…"] } ],
  "teamStats": [ { "label": "控球率", "home": "58%", "away": "42%", "homePct": 58 } ],
  "best": [ { "teamZh": "曼城", "items": [ { "label": "射门最多", "playerZh": "哈兰德",
                                            "playerEn": "…", "value": "5" } ] } ],
  "rosters": [ { "teamZh": "曼城", "formation": "4-2-3-1", "players": [ {
      "nameZh": "哈兰德", "nameEn": "Erling Haaland", "jersey": "9", "position": "中锋",
      "starter": true, "subbedIn": false, "subbedOut": false, "subForZh": "",
      "goals": 1, "assists": 1, "shots": 4, "shotsOnTarget": 2, "fouls": 0,
      "foulsSuffered": 1, "offsides": 0, "yellow": 0, "red": 0,
      "saves": 0, "goalsConceded": 0, "ownGoals": 0, "appearances": 1 } ] } ],
  "form": [ { "teamZh": "曼城", "games": [ { "date": "…", "opponentZh": "…",
              "score": "2-1", "result": "胜", "home": true } ] } ],
  "headToHead": [ { "date": "…", "homeZh": "…", "awayZh": "…",
                    "homeScore": "2", "awayScore": "1" } ],
  "commentary": [ { "clock": "17'", "text": "Goal! …（英文原文）" } ] }
```

详情文件只保留赛程窗口内（已结束/进行中 + 未来 2 天开赛）的比赛，滚出窗口自动删除；
`fixtures.json` 的 `detailPath` 指向对应文件（相对 `feeds/` 的路径）。

## 数据源

- **新闻**：虎扑（RSSHub 分类源）、懂球帝（直连公开 JSON 接口，RSSHub 兜底）、
  BBC Sport Football、Sky Sports Football / Premier League、The Guardian Football、
  ESPN Soccer（英文正文抓原文页翻译：BBC/Guardian/Sky 文章正文区、ESPN content API）。
- **赛程/积分榜/球员/比赛详情/本轮进球**：ESPN 公开接口
  （scoreboard / standings / statistics / summary）。
- **集锦视频**：各联赛 B站官方账号搜索接口（标题本来就是中文）。

RSSHub 默认依次尝试公共实例 `rsshub.rssforever.com`、`rsshub.app`（官方实例在部分网络下返回 403）。
自建 RSSHub 时设置环境变量 `RSSHUB_BASE=https://你的实例` 即可。

## 翻译

1. **DeepL（可选）**：设置环境变量 `DEEPL_API_KEY` 后优先使用。
   Key 只从环境变量 / GitHub Secrets 读取，**不要写进代码或提交到仓库**。
2. **Google 免费接口 + MyMemory 免费 API（兜底，无需 Key）**：额度按 IP 计、较小；
   在仓库 Settings → Secrets and variables → Actions → Variables 里设置
   `MYMEMORY_EMAIL` 为你自己的邮箱，可大幅提高 MyMemory 免费额度。
3. 译文缓存在 `cache/translations.json`、中文正文缓存在 `cache/bodies.json`，
   随仓库提交，之后只翻译新条目/新球员名；
   额度耗尽时保留英文原文或中文摘要，下轮自动重试，不会中断生成。

## 本地运行

仅用 Python 3 标准库，无第三方依赖：

```bash
python3 generate.py
```

可选环境变量：`RSSHUB_BASE`、`FEED_BASE_URL`（订阅地址前缀）、
`MAX_TRANSLATE_CALLS`（单轮翻译请求上限，默认 1500）、
`MAX_BODY_FETCH`（单轮最多抓正文条数，默认 220）、
`SKIP_NEWS=1` / `SKIP_DATA=1`（只生成一半，调试用）、
`DEEPL_API_KEY` / `DEEPL_API_URL` / `MYMEMORY_EMAIL`。

## 自动更新

`.github/workflows/update.yml`：全天每 3 小时一次（北京时间 07/10/13/16/19/22/01/04 点）
（cron UTC `0 2,5,8,11,14,17,20,23 * * *`）运行生成脚本，有变化时自动提交
`feeds/`（含 `feeds/data/` JSON）与 `cache/`；也可在 Actions 页面手动触发（workflow_dispatch）。
与足球信息站空间的每轮刷新/推送同一节奏。
