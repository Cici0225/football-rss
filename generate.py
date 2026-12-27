#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
足球中文 RSS 生成器
====================
抓取：虎扑（RSSHub 分类源）、懂球帝（RSSHub 分类 tab，失败时直连其公开 JSON 接口兜底）、
      BBC Sport Football、Sky Sports Football / Premier League、The Guardian Football、ESPN Soccer。
处理：屏蔽中国足球相关内容 → 标题去重 → 英文标题/摘要翻译成中文（带缓存）→ 按关键词分类。
输出：feeds/ 下 11 个 RSS 2.0 XML（全部/英超/西甲/意甲/德甲/法甲/欧战/欧洲杯/世界杯/转会/比赛）
      + feeds/football.opml + feeds/stats.json。

翻译（按优先级，任一成功即用，失败保留英文原文、下次运行重试）：
  1. DeepL：仅当环境变量 DEEPL_API_KEY 存在时启用（Key 只从环境/Secrets 读，绝不写进代码或仓库）。
             可选 DEEPL_API_URL 覆盖接口地址（默认免费版 https://api-free.deepl.com/v2/translate）。
  2. MyMemory 免费 API（无需 Key）：https://api.mymemory.translated.net/get
             匿名额度按 IP 计、较小；设置环境变量 MYMEMORY_EMAIL（你自己的邮箱）可大幅提高免费额度。
  翻译结果缓存在 cache/translations.json，随仓库提交，后续运行只译新条目。
  遇到额度耗尽会熔断（本轮不再继续请求），避免无谓重试。

仅用 Python 标准库，无第三方依赖。用法：python3 generate.py
可选环境变量：
  RSSHUB_BASE        RSSHub 实例地址（默认依次尝试公共实例 rsshub.rssforever.com、rsshub.app）
  FEED_BASE_URL      OPML 里订阅地址的前缀（默认占位符，GitHub Actions 会自动填真实 raw 地址）
  MAX_TRANSLATE_CALLS  单轮最多翻译请求数（默认 300，先译全部标题、再译摘要）
  DEEPL_API_KEY / DEEPL_API_URL / MYMEMORY_EMAIL  见上
"""

import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FEEDS_DIR = ROOT / "feeds"
CACHE_FILE = ROOT / "cache" / "translations.json"
CST = timezone(timedelta(hours=8))

BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
FEED_UA = "Feedly/1.0 (+http://www.feedly.com/fetcher.html)"  # ESPN 对浏览器 UA 返回 202 机器人校验

RSSHUB_BASES = [os.environ["RSSHUB_BASE"].rstrip("/")] if os.environ.get("RSSHUB_BASE") else [
    "https://rsshub.rssforever.com",  # 实测可用
    "https://rsshub.app",             # 官方实例（部分网络下 403，作为兜底）
]

# ---------------------------------------------------------------- 数据源
# kind: rss = 普通 RSS；rsshub = RSSHub 路径（多实例轮试）；dongqiudi = 懂球帝 tab（RSSHub 优先、直连 API 兜底）
# hint: 该源条目默认归入的分类（仍会叠加关键词分类）
SOURCES = [
    # 虎扑 RSSHub 分类源
    {"name": "虎扑足球", "kind": "rsshub", "path": "hupu/soccer", "lang": "zh"},
    {"name": "虎扑国际足球", "kind": "rsshub", "path": "hupu/all/soccer", "lang": "zh"},
    # 懂球帝分类 tab：1 头条 / 120 国际 / 3 英超 / 5 西甲 / 4 意甲 / 6 德甲（56 中超不抓）
    {"name": "懂球帝头条", "kind": "dongqiudi", "tab": 1, "lang": "zh"},
    {"name": "懂球帝国际", "kind": "dongqiudi", "tab": 120, "lang": "zh"},
    {"name": "懂球帝英超", "kind": "dongqiudi", "tab": 3, "lang": "zh", "hint": "premier-league"},
    {"name": "懂球帝西甲", "kind": "dongqiudi", "tab": 5, "lang": "zh", "hint": "la-liga"},
    {"name": "懂球帝意甲", "kind": "dongqiudi", "tab": 4, "lang": "zh", "hint": "serie-a"},
    {"name": "懂球帝德甲", "kind": "dongqiudi", "tab": 6, "lang": "zh", "hint": "bundesliga"},
    # 英文源（标题/摘要自动翻译）
    {"name": "BBC Sport", "kind": "rss", "lang": "en",
     "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "Sky Sports", "kind": "rss", "lang": "en",
     "url": "https://www.skysports.com/rss/11095"},          # Football
    {"name": "Sky Sports 英超", "kind": "rss", "lang": "en", "hint": "premier-league",
     "url": "https://www.skysports.com/rss/11661"},          # Premier League
    {"name": "The Guardian", "kind": "rss", "lang": "en",
     "url": "https://www.theguardian.com/football/rss"},
    {"name": "ESPN", "kind": "rss", "lang": "en", "ua": FEED_UA,
     "url": "https://www.espn.com/espn/rss/soccer/news"},
]

# ---------------------------------------------------------------- 分类定义
CATEGORIES = [
    ("all", "全部", "虎扑 / 懂球帝 / BBC / Sky / Guardian / ESPN 足球新闻汇总（已屏蔽中国足球，英文自动翻译）"),
    ("premier-league", "英超", "英超联赛新闻"),
    ("la-liga", "西甲", "西甲联赛新闻"),
    ("serie-a", "意甲", "意甲联赛新闻"),
    ("bundesliga", "德甲", "德甲联赛新闻"),
    ("ligue-1", "法甲", "法甲联赛新闻"),
    ("european", "欧战", "欧冠 / 欧联杯 / 欧协联新闻"),
    ("euro", "欧洲杯", "欧洲杯新闻"),
    ("world-cup", "世界杯", "世界杯新闻"),
    ("transfers", "转会", "转会 / 签约 / 租借新闻"),
    ("matches", "比赛", "比赛战报 / 比分 / 阵容新闻"),
]
CAT_NAME = {slug: name for slug, name, _ in CATEGORIES}
FEED_LIMIT = {"all": 200}          # 其余分类默认 100 条
DEFAULT_LIMIT = 100

# 分类关键词（中文子串匹配 + 英文正则，球队名也算联赛归属）
KEYWORDS = {
    "premier-league": [
        "英超", "英格兰超级联赛", "premier league", "epl",
        "曼联", "曼城", "利物浦", "阿森纳", "切尔西", "热刺", "纽卡斯尔", "阿斯顿维拉",
        "布莱顿", "西汉姆", "埃弗顿", "狼队", "水晶宫", "富勒姆", "伯恩茅斯", "布伦特福德",
        "诺丁汉森林", "莱斯特城", "南安普顿", "伊普斯维奇", "利兹联", "桑德兰", "伯恩利",
        "manchester united", "man utd", "manchester city", "man city", "liverpool",
        "arsenal", "chelsea", "tottenham", "spurs", "newcastle", "aston villa",
        "brighton", "west ham", "everton", "wolves", "crystal palace", "fulham",
        "bournemouth", "brentford", "nottingham forest", "leicester", "southampton",
        "leeds united", "sunderland", "burnley",
    ],
    "la-liga": [
        "西甲", "西班牙甲级联赛", "la liga", "laliga",
        "皇马", "皇家马德里", "巴萨", "巴塞罗那", "马竞", "马德里竞技", "塞维利亚",
        "皇家社会", "比利亚雷亚尔", "贝蒂斯", "毕尔巴鄂", "瓦伦西亚", "赫罗纳", "奥萨苏纳",
        "塞尔塔", "马略卡", "阿拉维斯", "巴列卡诺", "赫塔费", "西班牙人", "莱万特", "埃尔切",
        "real madrid", "barcelona", "barça", "atletico madrid", "atlético", "sevilla",
        "real sociedad", "villarreal", "real betis", "athletic club", "valencia",
        "girona", "osasuna", "celta", "mallorca", "getafe", "espanyol",
    ],
    "serie-a": [
        "意甲", "意大利甲级联赛", "serie a",
        "国米", "国际米兰", "ac米兰", "米兰", "尤文", "尤文图斯", "那不勒斯", "罗马",
        "拉齐奥", "亚特兰大", "佛罗伦萨", "博洛尼亚", "都灵", "乌迪内斯", "热那亚",
        "科莫", "卡利亚里", "维罗纳", "帕尔马", "莱切", "恩波利", "威尼斯", "蒙扎", "萨索洛",
        "inter milan", "ac milan", "juventus", "napoli", "as roma", "lazio", "atalanta",
        "fiorentina", "bologna", "torino", "udinese", "genoa", "como", "cagliari",
    ],
    "bundesliga": [
        "德甲", "德国甲级联赛", "bundesliga",
        "拜仁", "拜仁慕尼黑", "多特", "多特蒙德", "勒沃库森", "莱比锡", "法兰克福",
        "斯图加特", "沃尔夫斯堡", "门兴", "弗赖堡", "霍芬海姆", "美因茨", "不来梅",
        "奥格斯堡", "柏林联合", "圣保利", "海登海姆", "科隆", "汉堡",
        "bayern", "borussia dortmund", "dortmund", "leverkusen", "rb leipzig",
        "eintracht frankfurt", "stuttgart", "wolfsburg", "gladbach", "freiburg",
        "hoffenheim", "mainz", "werder", "augsburg", "union berlin",
    ],
    "ligue-1": [
        "法甲", "法国甲级联赛", "ligue 1",
        "巴黎圣日耳曼", "大巴黎", "马赛", "摩纳哥", "里尔", "里昂", "尼斯", "朗斯",
        "雷恩", "南特", "斯特拉斯堡", "图卢兹", "布雷斯特", "欧塞尔", "勒阿弗尔", "洛里昂", "梅斯", "巴黎fc",
        "paris saint-germain", "psg", "marseille", "monaco", "lille", "lyon", "nice",
        "lens", "rennes", "nantes", "strasbourg", "toulouse", "brest",
    ],
    "european": [
        "欧冠", "欧洲冠军联赛", "欧联杯", "欧联", "欧协联", "欧会杯", "欧洲协会联赛",
        "champions league", "europa league", "conference league", "ucl", "uefa",
    ],
    "euro": [
        "欧洲杯", "欧锦赛", "european championship", "euro 2024", "euro 2028", "euro 2032",
        "euro qualifiers", "欧洲杯预选赛",
    ],
    "world-cup": [
        "世界杯", "世预赛", "world cup", "fifa world", "world cup qualifiers",
    ],
    "transfers": [
        "转会", "签约", "加盟", "租借", "续约", "离队", "官宣", "报价", "转会费",
        "自由身", "解约金", "买断", "引进", "冬窗", "夏窗", "转会窗", "免签", "签下",
        "transfer", "transfers", "signs", "signed", "signing", "loan deal", "on loan",
        "agree deal", "agrees deal", "medical", "release clause", "free agent",
        "transfer window", "deadline day", "gossip", "rumours", "rumors",
    ],
    "matches": [
        "战平", "击败", "绝杀", "逆转", "大胜", "惨败", "赛后", "首发阵容", "首发名单",
        "对阵", "迎战", "比赛日", "开球", "集锦", "进球集锦", "全场比分", "半场比分",
        "帽子戏法", "梅开二度", "点球大战", "加时赛", "零封", "扳平", "反超", "领先",
        "match report", "line-up", "lineup", "kick-off", "kick off", "full-time",
        "half-time", "hat-trick", "clean sheet", "equaliser", "equalizer",
        "beat", "beats", "defeat", "defeated", "draw", "draws", "win over", "wins over",
        "victory over", "comeback", "vs ",
    ],
}
SCORE_RE = re.compile(r"(?<!\d)\d{1,2}\s*[-:：]\s*\d{1,2}(?!\d)")  # 如 2-1 / 3:0

# ---------------------------------------------------------------- 屏蔽中国足球
BLOCK_KEYWORDS = [
    "中超", "中甲", "中乙", "中冠", "足协杯", "中国足协", "中国男足", "中国女足",
    "国足", "女足国家队", "中国队", "中国u23", "中国u21", "中国u20", "中国u17",
    "国奥", "国青", "国少", "归化球员", "归化国脚", "中国足球", "中国联赛",
    "上海海港", "上海申花", "山东泰山", "北京国安", "成都蓉城", "天津津门虎",
    "武汉三镇", "长春亚泰", "青岛海牛", "青岛西海岸", "深圳新鹏城", "梅州客家",
    "南通支云", "沧州雄狮", "广州队", "大连人", "大连英博", "云南玉昆", "浙江队",
    "河南队", "河南嵩山", "河北队", "江苏苏宁", "恒大", "上港", "鲁能", "申花", "国安",
    "chinese super league", "china national team", "chinese football",
    "shanghai port", "shanghai shenhua", "shandong taishan", "beijing guoan",
    "chengdu rongcheng", "zhejiang fc", "tianjin jinmen", "wuhan three towns",
]

# ---------------------------------------------------------------- 工具函数

def log(*args):
    print("[football-rss]", *args, flush=True)


def http_get(url, ua=BROWSER_UA, timeout=25, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": ua,
                "Accept": "application/rss+xml, application/xml, text/xml, application/json, */*",
                "Accept-Encoding": "gzip",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    data = gzip.decompress(data)
                return data
        except Exception as e:  # noqa: BLE001 - 抓取失败跳过该源即可
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def strip_html(text):
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(value.replace("Z", "+0000") if fmt.endswith("%z") else value, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=CST)
        except ValueError:
            continue
    return None


def localname(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_feed(data, source):
    """解析 RSS 2.0 / Atom，返回条目列表。"""
    items = []
    root = ET.fromstring(data)
    nodes = [n for n in root.iter() if localname(n.tag) in ("item", "entry")]
    for node in nodes:
        fields = {}
        image = ""
        image_width = -1
        # media:thumbnail / media:content（可能嵌在 media:group 里）/ enclosure：取最宽的一张
        for desc_node in node.iter():
            name = localname(desc_node.tag)
            url = desc_node.get("url") or ""
            if not url:
                continue
            if name in ("thumbnail", "content") or (
                    name == "enclosure"
                    and (desc_node.get("type") or "image").startswith("image")):
                try:
                    width = int(desc_node.get("width") or 0)
                except ValueError:
                    width = 0
                if width >= image_width:
                    image, image_width = url, width
        for child in node:
            name = localname(child.tag)
            if name == "link":
                href = child.get("href")
                if href and child.get("rel") in (None, "alternate"):
                    fields["link"] = href
                elif child.text and child.text.strip():
                    fields["link"] = child.text.strip()
            elif name in ("title", "description", "summary", "content", "pubDate",
                          "published", "updated", "date", "guid", "id", "author"):
                if name not in fields and child.text:
                    fields[name] = child.text.strip()
        if not image:
            # 虎扑等源图片只在正文 HTML 的 <img> 里，剥标签前先抽出来
            for key in ("description", "content", "summary"):
                m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']',
                              fields.get(key, ""), re.I)
                if m:
                    image = html.unescape(m.group(1))
                    break
        title = strip_html(fields.get("title", ""))
        link = (fields.get("link") or "").strip()
        if not title or not link:
            continue
        desc = strip_html(fields.get("description") or fields.get("summary") or "")
        if len(desc) > 600:
            desc = desc[:600].rstrip() + "…"
        # 去掉摘要里与标题完全重复的开头
        pub = parse_date(fields.get("pubDate") or fields.get("published")
                         or fields.get("updated") or fields.get("date"))
        items.append({
            "title": title, "link": link, "desc": desc, "image": image,
            "pub": pub, "source": source["name"], "lang": source["lang"],
            "hint": source.get("hint"),
        })
    return items


def fetch_dongqiudi_api(tab, source):
    """懂球帝公开 JSON 接口兜底（与 RSSHub 路由同源数据）。"""
    url = f"https://api.dongqiudi.com/app/tabs/web/{tab}.json"
    data = json.loads(http_get(url).decode("utf-8", "ignore"))
    items = []
    for a in data.get("articles", []):
        title = strip_html(a.get("title", ""))
        if not title or not a.get("id"):
            continue
        items.append({
            "title": title,
            "link": f"https://www.dongqiudi.com/articles/{a['id']}.html",
            "desc": strip_html(a.get("description") or a.get("b_description") or ""),
            "image": a.get("thumb", ""),
            "pub": parse_date(a.get("created_at")),
            "source": source["name"], "lang": "zh", "hint": source.get("hint"),
        })
    return items


def fetch_source(source):
    if source["kind"] == "rss":
        return parse_feed(http_get(source["url"], ua=source.get("ua", BROWSER_UA)), source)
    if source["kind"] == "rsshub":
        last_err = None
        for base in RSSHUB_BASES:
            try:
                return parse_feed(http_get(f"{base}/{source['path']}"), source)
            except Exception as e:  # noqa: BLE001
                last_err = e
                log(f"  RSSHub 实例失败 {base}/{source['path']}: {e}")
        raise last_err
    if source["kind"] == "dongqiudi":
        # 直连懂球帝接口优先：带缩略图和摘要；RSSHub 路由只有标题、无图
        try:
            items = fetch_dongqiudi_api(source["tab"], source)
            if items:
                return items
        except Exception as e:  # noqa: BLE001
            log(f"  懂球帝接口失败 tab={source['tab']}: {e}，改 RSSHub")
        path = f"dongqiudi/top_news/{source['tab']}"
        last_err = None
        for base in RSSHUB_BASES:
            try:
                return parse_feed(http_get(f"{base}/{path}"), source)
            except Exception as e:  # noqa: BLE001
                last_err = e
                log(f"  RSSHub 懂球帝失败 {base}/{path}: {e}")
        raise last_err
    raise ValueError(source["kind"])

# ---------------------------------------------------------------- 过滤 / 去重 / 分类

def is_blocked(item):
    text = f"{item['title']} {item['desc']}".lower()
    return any(kw in text for kw in BLOCK_KEYWORDS)


def norm_title(title):
    t = title.lower()
    t = re.sub(r"【[^】]*】|\[[^\]]*\]", "", t)                 # 去【快讯】等前缀
    t = re.sub(r"\s*[-|–—]\s*(bbc sport|sky sports|the guardian|espn.*|虎扑.*|懂球帝.*)$", "", t)
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", t)              # 只留字母数字汉字
    return t


def classify(item):
    text = f"{item['title']} {item['desc']}".lower()
    cats = set()
    if item.get("hint"):
        cats.add(item["hint"])
    for slug, kws in KEYWORDS.items():
        for kw in kws:
            if kw.isascii():
                if re.search(r"(?<![a-z])" + re.escape(kw.strip()) + r"(?![a-z])", text):
                    cats.add(slug)
                    break
            elif kw in text:
                cats.add(slug)
                break
    if SCORE_RE.search(item["title"]):
        cats.add("matches")
    return cats

# ---------------------------------------------------------------- 翻译

class Translator:
    def __init__(self):
        self.cache = {}
        if CACHE_FILE.exists():
            try:
                self.cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.cache = {}
        self.deepl_key = os.environ.get("DEEPL_API_KEY", "").strip()
        self.deepl_url = os.environ.get(
            "DEEPL_API_URL", "https://api-free.deepl.com/v2/translate").strip()
        self.mymemory_email = os.environ.get("MYMEMORY_EMAIL", "").strip()
        self.max_calls = int(os.environ.get("MAX_TRANSLATE_CALLS", "900"))
        self.calls = 0
        self.cache_hits = 0
        self.success = 0
        self.failed = 0
        self.quota_exhausted = False  # 熔断：额度耗尽后本轮不再请求
        self.consec_fail = 0          # 连续失败计数（防接口异常时空转）

    @staticmethod
    def needs_translation(text):
        if not text:
            return False
        cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
        letters = len(re.findall(r"[A-Za-z]", text))
        return letters >= 8 and cjk == 0

    def translate(self, text):
        """返回译文；失败/超预算返回 None（调用方保留原文）。"""
        if not self.needs_translation(text):
            return None
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if key in self.cache:
            self.cache_hits += 1
            return self.cache[key]
        if self.calls >= self.max_calls:
            return None
        result = None
        if self.deepl_key:
            result = self._deepl(text)
        if result is None:
            result = self._google(text)
        if result is None and not self.quota_exhausted:
            result = self._mymemory(text)
        if result:
            self.cache[key] = result
            self.success += 1
            self.consec_fail = 0
            return result
        self.failed += 1
        self.consec_fail += 1
        if self.consec_fail >= 10 and not self.quota_exhausted:
            self.quota_exhausted = True
            log("  翻译连续失败 10 次，本轮停止翻译，保留英文原文，下轮重试")
        return None

    def _deepl(self, text):
        self.calls += 1
        try:
            body = urllib.parse.urlencode({
                "text": text[:4000], "source_lang": "EN", "target_lang": "ZH",
            }).encode()
            req = urllib.request.Request(self.deepl_url, data=body, headers={
                "Authorization": f"DeepL-Auth-Key {self.deepl_key}",
                "Content-Type": "application/x-www-form-urlencoded",
            })
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["translations"][0]["text"].strip() or None
        except Exception as e:  # noqa: BLE001
            log(f"  DeepL 翻译失败（将尝试 MyMemory）: {e}")
            return None

    def _google(self, text):
        self.calls += 1
        params = {"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t",
                  "q": text[:1500]}
        url = ("https://translate.googleapis.com/translate_a/single?"
               + urllib.parse.urlencode(params))
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": BROWSER_UA}), timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
            time.sleep(0.15)
            return translated or None
        except Exception as e:  # noqa: BLE001
            log(f"  Google 翻译失败（将尝试 MyMemory）: {e}")
            return None

    def _mymemory(self, text):
        self.calls += 1
        params = {"q": text[:480], "langpair": "en|zh-CN"}  # MyMemory 单次上限约 500 字符
        if self.mymemory_email:
            params["de"] = self.mymemory_email
        url = "https://api.mymemory.translated.net/get?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": BROWSER_UA}), timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:  # 免费额度/频率上限：熔断，本轮不再请求
                self.quota_exhausted = True
                log("  MyMemory 返回 429（免费额度或频率上限），本轮停止翻译，保留英文原文；"
                    "设置 MYMEMORY_EMAIL 可提高额度，缓存条目不受影响")
            else:
                log(f"  MyMemory 请求失败: HTTP {e.code}")
            return None
        except Exception as e:  # noqa: BLE001
            log(f"  MyMemory 请求失败: {e}")
            return None
        translated = (data.get("responseData") or {}).get("translatedText", "").strip()
        details = str(data.get("responseDetails") or "")
        if (not translated or "MYMEMORY WARNING" in translated
                or "QUERY LENGTH LIMIT" in translated or "INVALID" in details.upper()):
            if "MYMEMORY WARNING" in translated or "quota" in details.lower():
                self.quota_exhausted = True
                log("  MyMemory 免费额度已耗尽，本轮停止翻译（保留英文原文，"
                    "设置 MYMEMORY_EMAIL 可提高额度；缓存条目不受影响）")
            return None
        time.sleep(0.25)  # 对免费接口保持克制
        return translated

    def save_cache(self):
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(self.cache, ensure_ascii=False, indent=0),
                              encoding="utf-8")

# ---------------------------------------------------------------- RSS / OPML 输出

def build_rss(slug, name, desc, items, base_url, now):
    rss = ET.Element("rss", {"version": "2.0",
                             "xmlns:media": "http://search.yahoo.com/mrss/"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = f"足球中文RSS · {name}"
    ET.SubElement(channel, "link").text = f"{base_url}/{slug}.xml"
    ET.SubElement(channel, "description").text = desc
    ET.SubElement(channel, "language").text = "zh-CN"
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(now)
    ET.SubElement(channel, "generator").text = "football-rss (generate.py)"
    for it in items:
        node = ET.SubElement(channel, "item")
        ET.SubElement(node, "title").text = it["title_zh"]
        ET.SubElement(node, "link").text = it["link"]
        guid = ET.SubElement(node, "guid", {"isPermaLink": "true"})
        guid.text = it["link"]
        if it["pub"]:
            ET.SubElement(node, "pubDate").text = format_datetime(it["pub"])
        parts = []
        if it["image"]:
            # description 嵌图：只认正文图片的阅读器也能显示
            parts.append(f'<p><img src="{html.escape(it["image"], quote=True)}" '
                         f'alt="{html.escape(it["title_zh"], quote=True)}"></p>')
        if it["desc_zh"]:
            parts.append(f"<p>{html.escape(it['desc_zh'])}</p>")
        if it["title_zh"] != it["title"]:
            parts.append(f"<p>原标题：{html.escape(it['title'])}</p>")
        parts.append(f"<p>来源：{html.escape(it['source'])}</p>")
        ET.SubElement(node, "description").text = "\n".join(parts)
        for cat in sorted(it["cats"]):
            ET.SubElement(node, "category").text = CAT_NAME.get(cat, cat)
        if it["image"]:
            ext = it["image"].split("?")[0].rsplit(".", 1)[-1].lower()
            mime = {"png": "image/png", "webp": "image/webp",
                    "gif": "image/gif"}.get(ext, "image/jpeg")
            ET.SubElement(node, "media:content",
                          {"url": it["image"], "medium": "image", "type": mime})
            ET.SubElement(node, "media:thumbnail", {"url": it["image"]})
            ET.SubElement(node, "enclosure",
                          {"url": it["image"], "type": mime, "length": "0"})
    ET.indent(rss, space="  ")
    return ET.tostring(rss, encoding="unicode", xml_declaration=True)


def build_opml(base_url, now):
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = "足球中文RSS"
    ET.SubElement(head, "dateCreated").text = format_datetime(now)
    body = ET.SubElement(opml, "body")
    folder = ET.SubElement(body, "outline", {"text": "足球中文RSS", "title": "足球中文RSS"})
    for slug, name, desc in CATEGORIES:
        ET.SubElement(folder, "outline", {
            "text": f"足球 · {name}", "title": f"足球 · {name}",
            "type": "rss", "xmlUrl": f"{base_url}/{slug}.xml",
            "htmlUrl": f"{base_url}/{slug}.xml", "description": desc,
        })
    ET.indent(opml, space="  ")
    return ET.tostring(opml, encoding="unicode", xml_declaration=True)

# ---------------------------------------------------------------- 主流程

def main():
    now = datetime.now(CST)
    base_url = os.environ.get(
        "FEED_BASE_URL",
        "https://raw.githubusercontent.com/OWNER/REPO/main/feeds").rstrip("/")

    all_items, source_stats = [], {}
    for source in SOURCES:
        try:
            items = fetch_source(source)
            source_stats[source["name"]] = len(items)
            log(f"{source['name']}: 抓到 {len(items)} 条")
            all_items.extend(items)  # 中文源在前，去重时优先保留中文标题
        except Exception as e:  # noqa: BLE001 - 单源失败不影响整体
            source_stats[source["name"]] = f"失败: {e}"
            log(f"{source['name']}: 抓取失败，已跳过（{e}）")

    total_raw = len(all_items)
    kept = [it for it in all_items if not is_blocked(it)]
    blocked = total_raw - len(kept)

    seen_titles, seen_links, deduped = set(), set(), []
    for it in kept:
        nt = norm_title(it["title"])
        if nt in seen_titles or it["link"] in seen_links:
            continue
        seen_titles.add(nt)
        seen_links.add(it["link"])
        deduped.append(it)
    log(f"原始 {total_raw} 条 → 屏蔽中国足球 {blocked} 条 → 去重后 {len(deduped)} 条"
        f"（去掉重复 {len(kept) - len(deduped)} 条）")

    for it in deduped:
        it["cats"] = classify(it)
        it["title_zh"] = it["title"]
        it["desc_zh"] = it["desc"]

    # 翻译：先全部标题，再摘要（额度有限时优先保证标题是中文）
    translator = Translator()
    mode = "DeepL + Google + MyMemory" if translator.deepl_key else "Google + MyMemory"
    log(f"翻译模式：{mode}（缓存已有 {len(translator.cache)} 条）")
    for it in deduped:
        zh = translator.translate(it["title"])
        if zh:
            it["title_zh"] = zh
    for it in deduped:
        if it["desc"] and it["desc"] != it["title"]:
            zh = translator.translate(it["desc"][:480])
            if zh:
                it["desc_zh"] = zh
    translator.save_cache()
    log(f"翻译：新译 {translator.success} 条，缓存命中 {translator.cache_hits} 条，"
        f"失败/保留原文 {translator.failed} 条，请求 {translator.calls} 次")

    deduped.sort(key=lambda it: it["pub"] or datetime.min.replace(tzinfo=timezone.utc),
                 reverse=True)

    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    counts = {}
    for slug, name, desc in CATEGORIES:
        if slug == "all":
            items = deduped[:FEED_LIMIT["all"]]
        else:
            items = [it for it in deduped if slug in it["cats"]][:DEFAULT_LIMIT]
        counts[slug] = len(items)
        (FEEDS_DIR / f"{slug}.xml").write_text(
            build_rss(slug, name, desc, items, base_url, now), encoding="utf-8")
        log(f"feeds/{slug}.xml（{name}）: {len(items)} 条")

    (FEEDS_DIR / "football.opml").write_text(build_opml(base_url, now), encoding="utf-8")
    stats = {
        "generated_at": now.isoformat(),
        "sources": source_stats,
        "raw": total_raw, "blocked_chinese_football": blocked,
        "after_dedup": len(deduped),
        "translation": {"mode": mode, "new": translator.success,
                        "cache_hits": translator.cache_hits,
                        "kept_original": translator.failed,
                        "quota_exhausted": translator.quota_exhausted},
        "feeds": {CAT_NAME[s]: counts[s] for s, _, _ in CATEGORIES},
    }
    (FEEDS_DIR / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    log("完成：11 个 RSS + OPML 已写入 feeds/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
