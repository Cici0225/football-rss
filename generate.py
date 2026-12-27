#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
足球中文 RSS 生成器
====================
抓取：虎扑（RSSHub 分类源）、懂球帝（RSSHub 分类 tab，失败时直连其公开 JSON 接口兜底）、
      BBC Sport Football、Sky Sports Football / Premier League、The Guardian Football、ESPN Soccer。
处理：屏蔽中国足球相关内容 → 标题去重 → 英文标题/摘要翻译成中文（带缓存）→ 按关键词分类
      → 抓取每条新闻原文正文、英文正文完整翻译成中文（带缓存 cache/bodies.json）。
输出：feeds/ 下 11 个 RSS 2.0 XML（全部/英超/西甲/意甲/德甲/法甲/欧战/欧洲杯/世界杯/转会/比赛，
      正文为完整中文，description + content:encoded）+ feeds/football.opml + feeds/stats.json
      + feeds/data/ 下按联赛分的 JSON 数据文件（赛程比分/积分榜/球员数据/进球集锦/比赛详情，
      供 Pilift 等应用直接拉取解析，入口 feeds/data/index.json）。

与足球信息站空间保持一致：同一套来源、分类、屏蔽规则、正文抽取与翻译口径；
空间每轮刷新/预加载时更新其 RSS，本仓库由 GitHub Actions 每 3 小时运行本脚本同步更新。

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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FEEDS_DIR = ROOT / "feeds"
DATA_DIR = FEEDS_DIR / "data"
CACHE_FILE = ROOT / "cache" / "translations.json"
BODY_CACHE_FILE = ROOT / "cache" / "bodies.json"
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
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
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
        desc_full = strip_html(fields.get("description") or fields.get("summary") or "")
        desc = desc_full
        if len(desc) > 600:
            desc = desc[:600].rstrip() + "…"
        # 去掉摘要里与标题完全重复的开头
        pub = parse_date(fields.get("pubDate") or fields.get("published")
                         or fields.get("updated") or fields.get("date"))
        items.append({
            "title": title, "link": link, "desc": desc, "desc_full": desc_full,
            "image": image,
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
            "desc_full": strip_html(a.get("description") or a.get("b_description") or ""),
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
        self.max_calls = int(os.environ.get("MAX_TRANSLATE_CALLS", "1500"))
        self.calls = 0
        self.cache_hits = 0
        self.success = 0
        self.failed = 0
        self.quota_exhausted = False  # 熔断：免费额度耗尽后本轮不再请求免费接口
        self.google_dead = False
        self.mymemory_dead = False
        self.consec_fail = 0          # 连续失败计数（防接口异常时空转）

    @staticmethod
    def needs_translation(text):
        if not text:
            return False
        cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
        letters = len(re.findall(r"[A-Za-z]", text))
        return letters >= 8 and cjk == 0

    def translate(self, text, force=False):
        """返回译文；失败/超预算返回 None（调用方保留原文）。
        force=True 时跳过长度门槛（球员名等短文本）。"""
        if force:
            if not text or not re.search(r"[A-Za-z]", text) or re.search(r"[\u4e00-\u9fff]", text):
                return None
        elif not self.needs_translation(text):
            return None
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if key in self.cache:
            self.cache_hits += 1
            return self.cache[key]
        if self.calls >= self.max_calls:
            return None
        if self.quota_exhausted and not self.deepl_key:
            return None
        result = None
        if self.deepl_key:
            result = self._deepl(text)
        if result is None and not self.google_dead:
            result = self._google(text)
        if result is None and not self.mymemory_dead:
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
        except urllib.error.HTTPError as e:
            if e.code == 429:
                self.google_dead = True
                if self.mymemory_dead:
                    self.quota_exhausted = True
                log("  Google 翻译返回 429（免费额度/频率上限），本轮停用 Google，"
                    "保留英文原文，下轮重试；缓存条目不受影响")
            else:
                log(f"  Google 翻译失败（将尝试 MyMemory）: {e}")
            return None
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
                self.mymemory_dead = True
                if self.google_dead:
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
                self.mymemory_dead = True
                if self.google_dead:
                    self.quota_exhausted = True
                log("  MyMemory 免费额度已耗尽，本轮停止翻译（保留英文原文，"
                    "设置 MYMEMORY_EMAIL 可提高额度；缓存条目不受影响）")
            return None
        time.sleep(0.25)  # 对免费接口保持克制
        return translated

    def translate_name(self, name):
        """球员名译中文（带缓存）；失败返回原名。"""
        name = (name or "").strip()
        if not name:
            return name
        return self.translate(name, force=True) or name

    @property
    def body_chunk_chars(self):
        # DeepL 单次可吃 4000 字；Google 免费接口约 1500 字，留余量分块。
        return 3800 if self.deepl_key else 1200

    def save_cache(self):
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(self.cache, ensure_ascii=False, indent=0),
                              encoding="utf-8")

# ---------------------------------------------------------------- RSS / OPML 输出

def build_rss(slug, name, desc, items, base_url, now):
    rss = ET.Element("rss", {"version": "2.0",
                             "xmlns:media": "http://search.yahoo.com/mrss/",
                             "xmlns:content": "http://purl.org/rss/1.0/modules/content/"})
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
        # 完整中文正文（抓不到全文时退回中文摘要），阅读器内直接读完，
        # 不用跳原网站看英文原文。
        body_zh = it.get("body_zh") or it["desc_zh"]
        for para in re.split(r"\n{2,}", body_zh or ""):
            para = para.strip()
            if para:
                parts.append(f"<p>{html.escape(para)}</p>")
        if it["title_zh"] != it["title"]:
            parts.append(f"<p>原标题：{html.escape(it['title'])}</p>")
        parts.append(f"<p>来源：{html.escape(it['source'])}</p>")
        body_html = "\n".join(parts)
        ET.SubElement(node, "description").text = body_html
        ET.SubElement(node, "content:encoded").text = body_html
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

# ---------------------------------------------------------------- 新闻完整中文正文
# 与足球信息站空间同一套规则（2026-12-28 实测）：虎扑/懂球帝文章页 <p>；
# BBC <article> 内 data-block=text/subheadline；Guardian 正文区；
# Sky JSON-LD articleBody；ESPN 用 content API 的 story（官网页面有机器人校验）。
# 英文正文逐段分块翻译成中文，缓存 cache/bodies.json，之后只抓/译新条目。

BOILERPLATE_RE = re.compile(
    r"^(sign up|subscribe|advertisement|image source|image caption|getty images|©|"
    r"copyright|read more|related (articles|stories|topics)|follow us|share this|"
    r"topics?:|tags?:|相关阅读|相关推荐|责任编辑|本文来源|原标题|点击查看|扫码|"
    r"关注我们|声明[:：]|免责声明|发布于\s*\d)"
    r"|newsletter promotion|kick off your evenings|^- .+ - ",
    re.I,
)

SOURCE_KIND = [
    ("BBC", "BBC"), ("Sky", "Sky Sports"), ("Guardian", "Guardian"),
    ("ESPN", "ESPN"), ("虎扑", "虎扑"), ("懂球帝", "懂球帝"),
]


def source_kind(source_name):
    for prefix, kind in SOURCE_KIND:
        if source_name.startswith(prefix):
            return kind
    return source_name


def clean_paragraphs(paras):
    seen, out, chars = set(), [], 0
    for raw in paras:
        p = re.sub(r"\s+", " ", raw).strip()
        if len(p) < 8 or p in seen or BOILERPLATE_RE.search(p):
            continue
        if len(p) < 30 and len(re.findall(r"[|·•>»]", p)) >= 2:
            continue
        seen.add(p)
        out.append(p)
        chars += len(p)
        if len(out) >= 90 or chars >= 30000:
            break
    return out


def paragraphs_from_html(page_html, min_len=20):
    paras = []
    for attrs, inner in re.findall(
            r"<(?:p|h2|h3)(\s[^>]*)?>(.*?)</(?:p|h2|h3)>", page_html, re.S | re.I):
        # 跳过标题/评论/页脚段落（如虎扑 bbs-header-title、discuss-card__content）
        if re.search(r"header-title|discuss|comment|footer", attrs or "", re.I):
            continue
        text = strip_html(inner)
        if len(text) >= min_len:
            paras.append(text)
    return clean_paragraphs(paras)


def extract_paragraphs(kind, page_html):
    if kind == "BBC":
        m = re.search(r"<article[^>]*>(.*?)</article>", page_html, re.S | re.I)
        article = m.group(1) if m else page_html
        blocks = re.findall(
            r'data-block="(?:text|subheadline)"[^>]*>(.*?)</div>\s*</div>\s*</div>',
            article, re.S | re.I)
        if blocks:
            paras = paragraphs_from_html("\n".join(blocks), min_len=2)
            if paras:
                return paras
        return paragraphs_from_html(article)
    if kind == "Guardian":
        at = page_html.find("article-body-commercial-selector")
        scope = page_html[at:at + 400000] if at >= 0 else page_html
        return paragraphs_from_html(scope)
    if kind == "Sky Sports":
        for raw in re.findall(
                r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
                page_html, re.S | re.I):
            try:
                parsed = json.loads(html.unescape(raw))
            except ValueError:
                continue
            for obj in parsed if isinstance(parsed, list) else [parsed]:
                if not isinstance(obj, dict):
                    continue
                body = obj.get("articleBody") or ""
                if len(body) < 200:
                    continue
                paras = (paragraphs_from_html(body) if "<p" in body
                         else clean_paragraphs(body.splitlines()))
                if paras:
                    return paras
        return []
    # 虎扑 / 懂球帝：文章页段落即帖子正文
    return paragraphs_from_html(page_html, min_len=10)


def fetch_article_paragraphs(item):
    kind = source_kind(item["source"])
    link = item["link"]
    if kind == "ESPN":
        m = re.search(r"/id/(\d+)", link)
        if not m:
            return []
        data = json.loads(http_get(
            f"https://content.core.api.espn.com/v1/sports/news/{m.group(1)}"
        ).decode("utf-8", "ignore"))
        headlines = data.get("headlines") or []
        story = headlines[0].get("story", "") if headlines else ""
        return paragraphs_from_html(story) if story else []
    page = http_get(link, timeout=20, retries=1).decode("utf-8", "ignore")
    return extract_paragraphs(kind, page)


def is_english_body(text):
    latin = len(re.findall(r"[A-Za-z]", text))
    han = len(re.findall(r"[\u4e00-\u9fff]", text))
    return latin > 200 and latin > han * 4


def translate_body(translator, paras):
    """英文正文分块译中文；任一块失败返回 None（退回摘要、下轮重试）。"""
    chunks, current, chars = [], [], 0
    for p in paras:
        if current and chars + len(p) > translator.body_chunk_chars:
            chunks.append(current)
            current, chars = [], 0
        current.append(p)
        chars += len(p)
    if current:
        chunks.append(current)
    out = []
    for chunk in chunks:
        zh = translator.translate("\n\n".join(chunk))
        if not zh or not re.search(r"[\u4e00-\u9fff]", zh):
            return None
        out.extend(p.strip() for p in re.split(r"\n{2,}", zh) if p.strip())
    return out


class BodyCache:
    def __init__(self):
        self.cache = {}
        if BODY_CACHE_FILE.exists():
            try:
                self.cache = json.loads(BODY_CACHE_FILE.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.cache = {}

    def save(self):
        # 只留最近 21 天，与空间侧一致，避免仓库无限膨胀
        cutoff = time.time() - 21 * 86400
        self.cache = {k: v for k, v in self.cache.items()
                      if isinstance(v, dict) and v.get("ts", 0) >= cutoff}
        BODY_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        BODY_CACHE_FILE.write_text(
            json.dumps(self.cache, ensure_ascii=False, indent=0), encoding="utf-8")


def fill_bodies(items, translator, body_cache):
    """给条目填 body_zh（完整中文正文）。抓取并行、翻译串行（护免费额度）。
    返回 (全文条数, 摘要兜底条数)。"""
    max_fetch = int(os.environ.get("MAX_BODY_FETCH", "220"))
    now_ts = time.time()
    todo = []
    full = summary = 0
    for it in items:
        hit = body_cache.cache.get(it["link"])
        if hit and hit.get("status") == "full" and hit.get("body_zh"):
            it["body_zh"] = hit["body_zh"]
            full += 1
        elif hit and now_ts - hit.get("ts", 0) < 1200:
            it["body_zh"] = hit.get("body_zh") or it["desc_zh"]
            summary += 1
        else:
            todo.append(it)
    todo = todo[:max_fetch]
    for it in items:
        it.setdefault("body_zh", it["desc_zh"])

    fetched = {}
    if todo:
        def _fetch(it):
            try:
                paras = fetch_article_paragraphs(it)
                if not paras and len(it.get("desc_full", "")) >= 200:
                    # 页面抓不到时用源描述兜底（虎扑描述本身就是全文）
                    paras = clean_paragraphs([it["desc_full"]])
                return it["link"], paras
            except Exception as e:  # noqa: BLE001 - 单条失败退回摘要
                log(f"  正文抓取失败 {it['source']} {it['link'][:70]}: {e}")
                return it["link"], []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for link, paras in pool.map(_fetch, todo):
                fetched[link] = paras

    for it in todo:
        paras = fetched.get(it["link"]) or []
        total = sum(len(p) for p in paras)
        body_zh, status = "", "summary"
        if paras and total >= 120:
            original = "\n\n".join(paras)
            if is_english_body(original):
                translated = translate_body(translator, paras)
                if translated:
                    body_zh, status = "\n\n".join(translated), "full"
            else:
                body_zh, status = original, "full"
        if status == "full":
            it["body_zh"] = body_zh
            full += 1
        else:
            it["body_zh"] = it["desc_zh"]
            summary += 1
        body_cache.cache[it["link"]] = {
            "body_zh": it["body_zh"], "status": status,
            "source": it["source"], "ts": int(now_ts),
        }
    body_cache.save()
    return full, summary


# ---------------------------------------------------------------- JSON 数据文件（供 Pilift 等应用拉取）
# 与足球信息站空间同一套 ESPN 接口与中文口径：赛程比分（昨天到未来 5 天）、
# 积分榜、球员数据（射手/助攻榜各前 30）、本轮进球集锦（联赛 B站官方账号视频
# + 本轮进球明细）、比赛详情（进程/技术统计/阵容球员数据/近5场/交锋/文字直播）。
# 路径稳定：feeds/data/index.json 为入口，feeds/data/<联赛slug>/ 下
# fixtures.json / standings.json / players.json / highlights.json /
# matches/<eventId>.json。字段结构见 README「JSON 数据文件」。

LEAGUES = [
    ("premier-league", "英超", "eng.1"),
    ("la-liga", "西甲", "esp.1"),
    ("serie-a", "意甲", "ita.1"),
    ("bundesliga", "德甲", "ger.1"),
    ("ligue-1", "法甲", "fra.1"),
    ("champions-league", "欧冠", "uefa.champions"),
    ("europa-league", "欧联", "uefa.europa"),
    ("euro", "欧洲杯", "uefa.euro"),
    ("world-cup", "世界杯", "fifa.world"),
]

# ESPN 球队英文名 → 中文通用译名（与空间 TEAM_ZH 字典同步，2026-12-28）
TEAM_ZH = {
 "Arsenal": "阿森纳",
 "Aston Villa": "阿斯顿维拉",
 "Bournemouth": "伯恩茅斯",
 "Brentford": "布伦特福德",
 "Brighton": "布莱顿",
 "Brighton & Hove Albion": "布莱顿",
 "C Palace": "水晶宫",
 "Crystal Palace": "水晶宫",
 "Chelsea": "切尔西",
 "Coventry": "考文垂",
 "Coventry City": "考文垂",
 "Everton": "埃弗顿",
 "Fulham": "富勒姆",
 "Hull": "赫尔城",
 "Hull City": "赫尔城",
 "Ipswich": "伊普斯维奇",
 "Ipswich Town": "伊普斯维奇",
 "Leeds": "利兹联",
 "Leeds United": "利兹联",
 "Liverpool": "利物浦",
 "Man City": "曼城",
 "Manchester City": "曼城",
 "Man Utd": "曼联",
 "Manchester United": "曼联",
 "Newcastle": "纽卡斯尔",
 "Newcastle United": "纽卡斯尔",
 "Nottm Forest": "诺丁汉森林",
 "Nottingham Forest": "诺丁汉森林",
 "Spurs": "热刺",
 "Tottenham": "热刺",
 "Tottenham Hotspur": "热刺",
 "Sunderland": "桑德兰",
 "West Ham": "西汉姆联",
 "West Ham United": "西汉姆联",
 "Wolves": "狼队",
 "Wolverhampton Wanderers": "狼队",
 "Leicester": "莱斯特城",
 "Leicester City": "莱斯特城",
 "Southampton": "南安普顿",
 "Burnley": "伯恩利",
 "Sheffield Utd": "谢菲尔德联",
 "Sheffield United": "谢菲尔德联",
 "Sheffield Wed": "谢菲尔德星期三",
 "Sheffield Wednesday": "谢菲尔德星期三",
 "Luton": "卢顿",
 "Luton Town": "卢顿",
 "Middlesbrough": "米德尔斯堡",
 "Blackburn": "布莱克本",
 "Blackburn Rovers": "布莱克本",
 "Norwich": "诺维奇",
 "Norwich City": "诺维奇",
 "Watford": "沃特福德",
 "West Brom": "西布朗",
 "West Bromwich Albion": "西布朗",
 "Birmingham": "伯明翰",
 "Birmingham City": "伯明翰",
 "Stoke": "斯托克城",
 "Stoke City": "斯托克城",
 "Swansea": "斯旺西",
 "Swansea City": "斯旺西",
 "Cardiff": "卡迪夫",
 "Cardiff City": "卡迪夫",
 "Preston": "普雷斯顿",
 "Preston North End": "普雷斯顿",
 "Millwall": "米尔沃尔",
 "QPR": "女王公园巡游者",
 "Derby": "德比郡",
 "Derby County": "德比郡",
 "Portsmouth": "朴茨茅斯",
 "Oxford Utd": "牛津联",
 "Oxford United": "牛津联",
 "Bristol City": "布里斯托尔城",
 "Charlton": "查尔顿",
 "Charlton Athletic": "查尔顿",
 "Wrexham": "雷克瑟姆",
 "Plymouth": "普利茅斯",
 "Plymouth Argyle": "普利茅斯",
 "Alavés": "阿拉维斯",
 "Alaves": "阿拉维斯",
 "Athletic": "毕尔巴鄂竞技",
 "Athletic Club": "毕尔巴鄂竞技",
 "Athletic Bilbao": "毕尔巴鄂竞技",
 "Atlético": "马德里竞技",
 "Atletico": "马德里竞技",
 "Atlético Madrid": "马德里竞技",
 "Atletico Madrid": "马德里竞技",
 "Barcelona": "巴塞罗那",
 "Betis": "皇家贝蒂斯",
 "Real Betis": "皇家贝蒂斯",
 "Celta Vigo": "塞尔塔",
 "Celta de Vigo": "塞尔塔",
 "Deportivo": "拉科鲁尼亚",
 "Deportivo La Coruña": "拉科鲁尼亚",
 "Elche": "埃尔切",
 "Espanyol": "西班牙人",
 "Getafe": "赫塔费",
 "Levante": "莱万特",
 "Málaga": "马拉加",
 "Malaga": "马拉加",
 "Osasuna": "奥萨苏纳",
 "Racing": "桑坦德竞技",
 "Racing Santander": "桑坦德竞技",
 "Rayo": "巴列卡诺",
 "Rayo Vallecano": "巴列卡诺",
 "Real Madrid": "皇家马德里",
 "Real Sociedad": "皇家社会",
 "Sevilla": "塞维利亚",
 "Valencia": "瓦伦西亚",
 "Villarreal": "比利亚雷亚尔",
 "Girona": "赫罗纳",
 "Mallorca": "马略卡",
 "Las Palmas": "拉斯帕尔马斯",
 "Valladolid": "巴利亚多利德",
 "Real Valladolid": "巴利亚多利德",
 "Leganés": "莱加内斯",
 "Leganes": "莱加内斯",
 "Oviedo": "奥维耶多",
 "Real Oviedo": "奥维耶多",
 "Almería": "阿尔梅里亚",
 "Almeria": "阿尔梅里亚",
 "Cádiz": "加的斯",
 "Cadiz": "加的斯",
 "Granada": "格拉纳达",
 "Tenerife": "特内里费",
 "Sporting Gijón": "希洪竞技",
 "Sporting Gijon": "希洪竞技",
 "Zaragoza": "萨拉戈萨",
 "Real Zaragoza": "萨拉戈萨",
 "Eibar": "埃瓦尔",
 "Huesca": "韦斯卡",
 "Mirandés": "米兰德斯",
 "Mirandes": "米兰德斯",
 "Córdoba": "科尔多瓦",
 "Cordoba": "科尔多瓦",
 "Castellón": "卡斯特利翁",
 "Castellon": "卡斯特利翁",
 "Burgos": "布尔戈斯",
 "Albacete": "阿尔巴塞特",
 "Ceuta": "休达",
 "Andorra": "安道尔",
 "Cultural Leonesa": "莱昂文化",
 "Real Sociedad B": "皇家社会B队",
 "AS Roma": "罗马",
 "Roma": "罗马",
 "Atalanta": "亚特兰大",
 "Bologna": "博洛尼亚",
 "Cagliari": "卡利亚里",
 "Como": "科莫",
 "Fiorentina": "佛罗伦萨",
 "Frosinone": "弗罗西诺内",
 "Genoa": "热那亚",
 "Inter Milan": "国际米兰",
 "Inter": "国际米兰",
 "Juventus": "尤文图斯",
 "Lazio": "拉齐奥",
 "Lecce": "莱切",
 "Milan": "AC米兰",
 "AC Milan": "AC米兰",
 "Monza": "蒙扎",
 "Napoli": "那不勒斯",
 "Parma": "帕尔马",
 "Sassuolo": "萨索洛",
 "Torino": "都灵",
 "Udinese": "乌迪内斯",
 "Venezia": "威尼斯",
 "Empoli": "恩波利",
 "Verona": "维罗纳",
 "Hellas Verona": "维罗纳",
 "Cremonese": "克雷莫内塞",
 "Pisa": "比萨",
 "Sampdoria": "桑普多利亚",
 "Palermo": "巴勒莫",
 "Bari": "巴里",
 "Catanzaro": "卡坦扎罗",
 "Cesena": "切塞纳",
 "Modena": "摩德纳",
 "Spezia": "斯佩齐亚",
 "Salernitana": "萨勒尼塔纳",
 "Brescia": "布雷西亚",
 "Reggiana": "雷焦安纳",
 "Carrarese": "卡拉雷塞",
 "Mantova": "曼托瓦",
 "Juve Stabia": "尤文斯塔比亚",
 "Padova": "帕多瓦",
 "Avellino": "阿韦利诺",
 "Pescara": "佩斯卡拉",
 "Entella": "恩泰拉",
 "Südtirol": "南蒂罗尔",
 "Sudtirol": "南蒂罗尔",
 "Augsburg": "奥格斯堡",
 "FC Augsburg": "奥格斯堡",
 "Bayern": "拜仁慕尼黑",
 "Bayern Munich": "拜仁慕尼黑",
 "Bremen": "云达不来梅",
 "Werder Bremen": "云达不来梅",
 "Cologne": "科隆",
 "1. FC Köln": "科隆",
 "FC Cologne": "科隆",
 "Dortmund": "多特蒙德",
 "Borussia Dortmund": "多特蒙德",
 "Elversberg": "埃尔弗斯贝格",
 "Frankfurt": "法兰克福",
 "Eintracht Frankfurt": "法兰克福",
 "Freiburg": "弗赖堡",
 "SC Freiburg": "弗赖堡",
 "Gladbach": "门兴格拉德巴赫",
 "Borussia Mönchengladbach": "门兴格拉德巴赫",
 "Borussia Monchengladbach": "门兴格拉德巴赫",
 "Hamburg": "汉堡",
 "Hamburger SV": "汉堡",
 "Hoffenheim": "霍芬海姆",
 "TSG Hoffenheim": "霍芬海姆",
 "Leverkusen": "勒沃库森",
 "Bayer Leverkusen": "勒沃库森",
 "Mainz": "美因茨",
 "Mainz 05": "美因茨",
 "Paderborn": "帕德博恩",
 "SC Paderborn": "帕德博恩",
 "RB Leipzig": "莱比锡红牛",
 "Schalke": "沙尔克04",
 "Schalke 04": "沙尔克04",
 "Stuttgart": "斯图加特",
 "VfB Stuttgart": "斯图加特",
 "Union Berlin": "柏林联合",
 "1. FC Union Berlin": "柏林联合",
 "Wolfsburg": "沃尔夫斯堡",
 "VfL Wolfsburg": "沃尔夫斯堡",
 "Heidenheim": "海登海姆",
 "1. FC Heidenheim": "海登海姆",
 "St Pauli": "圣保利",
 "FC St. Pauli": "圣保利",
 "Bochum": "波鸿",
 "VfL Bochum": "波鸿",
 "Kiel": "基尔",
 "Holstein Kiel": "基尔",
 "Hertha": "柏林赫塔",
 "Hertha Berlin": "柏林赫塔",
 "Darmstadt": "达姆施塔特",
 "Hannover": "汉诺威",
 "Hannover 96": "汉诺威",
 "Nürnberg": "纽伦堡",
 "Nurnberg": "纽伦堡",
 "Kaiserslautern": "凯泽斯劳滕",
 "Düsseldorf": "杜塞尔多夫",
 "Dusseldorf": "杜塞尔多夫",
 "Fortuna Düsseldorf": "杜塞尔多夫",
 "Karlsruhe": "卡尔斯鲁厄",
 "Magdeburg": "马格德堡",
 "Bielefeld": "比勒费尔德",
 "Arminia Bielefeld": "比勒费尔德",
 "Dresden": "德累斯顿",
 "Dynamo Dresden": "德累斯顿",
 "Münster": "明斯特",
 "Munster": "明斯特",
 "Braunschweig": "布伦瑞克",
 "Fürth": "菲尔特",
 "Furth": "菲尔特",
 "Greuther Fürth": "菲尔特",
 "Angers": "昂热",
 "Auxerre": "欧塞尔",
 "Brest": "布雷斯特",
 "Le Havre AC": "勒阿弗尔",
 "Le Havre": "勒阿弗尔",
 "Le Mans": "勒芒",
 "Lens": "朗斯",
 "RC Lens": "朗斯",
 "Lille": "里尔",
 "LOSC Lille": "里尔",
 "Lorient": "洛里昂",
 "Lyon": "里昂",
 "Olympique Lyonnais": "里昂",
 "Marseille": "马赛",
 "Olympique Marseille": "马赛",
 "Monaco": "摩纳哥",
 "AS Monaco": "摩纳哥",
 "Nice": "尼斯",
 "OGC Nice": "尼斯",
 "PSG": "巴黎圣日耳曼",
 "Paris Saint-Germain": "巴黎圣日耳曼",
 "Paris FC": "巴黎FC",
 "Rennes": "雷恩",
 "Stade Rennais": "雷恩",
 "Strasbourg": "斯特拉斯堡",
 "RC Strasbourg": "斯特拉斯堡",
 "Toulouse": "图卢兹",
 "Toulouse FC": "图卢兹",
 "Troyes": "特鲁瓦",
 "Nantes": "南特",
 "FC Nantes": "南特",
 "Reims": "兰斯",
 "Stade de Reims": "兰斯",
 "Montpellier": "蒙彼利埃",
 "Saint-Étienne": "圣埃蒂安",
 "Saint-Etienne": "圣埃蒂安",
 "Metz": "梅斯",
 "FC Metz": "梅斯",
 "Clermont": "克莱蒙",
 "Bastia": "巴斯蒂亚",
 "Guingamp": "甘冈",
 "Amiens": "亚眠",
 "Red Star": "红星",
 "Dunkerque": "敦刻尔克",
 "Annecy": "安纳西",
 "Laval": "拉瓦勒",
 "Rodez": "罗德兹",
 "Grenoble": "格勒诺布尔",
 "Pau": "波城",
 "Ajaccio": "阿雅克肖",
 "Caen": "卡昂",
 "AEK Athens": "雅典AEK",
 "Bodo/Glimt": "博德闪耀",
 "Bodø/Glimt": "博德闪耀",
 "Club Brugge": "布鲁日",
 "FC Porto": "波尔图",
 "Porto": "波尔图",
 "Fenerbahce": "费内巴切",
 "Fenerbahçe": "费内巴切",
 "Feyenoord": "费耶诺德",
 "Galatasaray": "加拉塔萨雷",
 "LASK Linz": "林茨LASK",
 "LASK": "林茨LASK",
 "PSV": "埃因霍温",
 "PSV Eindhoven": "埃因霍温",
 "S Bratislava": "布拉迪斯拉发斯洛万",
 "Slovan Bratislava": "布拉迪斯拉发斯洛万",
 "Sabah": "萨巴赫",
 "Shakhtar": "顿涅茨克矿工",
 "Shakhtar Donetsk": "顿涅茨克矿工",
 "Slavia Prague": "布拉格斯拉维亚",
 "Sporting": "葡萄牙体育",
 "Sporting CP": "葡萄牙体育",
 "Viking FK": "维京",
 "Viking": "维京",
 "AZ Alkmaar": "阿尔克马尔",
 "Anderlecht": "安德莱赫特",
 "Ararat-Armenia": "阿拉拉特-亚美尼亚",
 "Benfica": "本菲卡",
 "Besiktas": "贝西克塔斯",
 "Beşiktaş": "贝西克塔斯",
 "Celtic": "凯尔特人",
 "Dinamo Zagreb": "萨格勒布迪纳摩",
 "Ferencvaros": "费伦茨瓦罗斯",
 "Ferencváros": "费伦茨瓦罗斯",
 "Hapoel Be'er": "贝尔谢巴夏普尔",
 "Hapoel Be'er Sheva": "贝尔谢巴夏普尔",
 "Jagiellonia": "雅盖隆",
 "Jagiellonia Bialystok": "雅盖隆",
 "Lech Poznan": "波兹南莱赫",
 "Lech Poznań": "波兹南莱赫",
 "Levski Sofia": "索非亚列夫斯基",
 "Lillestrom": "利勒斯特罗姆",
 "Lillestrøm": "利勒斯特罗姆",
 "NEC": "奈梅亨",
 "NK Celje": "采列",
 "Celje": "采列",
 "OFI Crete": "克里特OFI",
 "OFI": "克里特OFI",
 "Olympiacos": "奥林匹亚科斯",
 "Omonia": "奥莫尼亚",
 "RB Salzburg": "萨尔茨堡红牛",
 "Salzburg": "萨尔茨堡红牛",
 "Sparta": "布拉格斯巴达",
 "Sparta Prague": "布拉格斯巴达",
 "Sturm Graz": "格拉茨风暴",
 "Torreense": "托雷恩塞",
 "Union SG": "圣吉罗斯联合",
 "Union Saint-Gilloise": "圣吉罗斯联合",
 "Viktoria Plzen": "比尔森胜利",
 "Viktoria Plzeň": "比尔森胜利",
 "Ajax": "阿贾克斯",
 "Rangers": "流浪者",
 "Young Boys": "年轻人",
 "Copenhagen": "哥本哈根",
 "FC Copenhagen": "哥本哈根",
 "Malmö": "马尔默",
 "Malmo": "马尔默",
 "Midtjylland": "中日德兰",
 "Rosenborg": "罗森博格",
 "Brann": "布兰",
 "Molde": "莫尔德",
 "HJK": "赫尔辛基",
 "Legia": "华沙莱吉亚",
 "Legia Warsaw": "华沙莱吉亚",
 "Raków": "琴斯托霍瓦",
 "Rakow": "琴斯托霍瓦",
 "Maccabi Tel Aviv": "特拉维夫马卡比",
 "Ludogorets": "卢多戈雷茨",
 "FCSB": "布加勒斯特星",
 "CFR Cluj": "克卢日",
 "Partizan": "贝尔格莱德游击",
 "Red Star Belgrade": "贝尔格莱德红星",
 "Hajduk Split": "哈伊杜克",
 "Rijeka": "里耶卡",
 "Maribor": "马里博尔",
 "Olimpija": "卢布尔雅那奥林匹亚",
 "Banik Ostrava": "俄斯特拉发巴尼克",
 "Sigma Olomouc": "奥洛穆茨",
 "Panathinaikos": "帕纳辛奈科斯",
 "PAOK": "塞萨洛尼基",
 "Aris": "阿里斯",
 "Trabzonspor": "特拉布宗体育",
 "Basaksehir": "巴萨克谢希尔",
 "Başakşehir": "巴萨克谢希尔",
 "Samsunspor": "萨姆松体育",
 "Goztepe": "格兹特佩",
 "Göztepe": "格兹特佩",
 "Braga": "布拉加",
 "Vitoria Guimaraes": "吉马良斯",
 "Vitória Guimarães": "吉马良斯",
 "Rio Ave": "里奥阿维",
 "Santa Clara": "圣克拉拉",
 "Gil Vicente": "吉尔维森特",
 "Famalicao": "法马利康",
 "Famalicão": "法马利康",
 "Moreirense": "莫雷拉人",
 "Arouca": "阿鲁卡",
 "Estoril": "埃斯托里尔",
 "Casa Pia": "卡萨皮亚",
 "Nacional": "马德拉国民",
 "Alverca": "阿尔韦卡",
 "Tondela": "通德拉",
 "APOEL": "希腊人竞技",
 "Pafos": "帕福斯",
 "AEK Larnaca": "拉纳卡AEK",
 "Anorthosis": "阿诺索西斯",
 "Sheriff": "蒂拉斯波尔谢里夫",
 "Petrocub": "彼得罗库布",
 "Zrinjski": "日林斯基",
 "Borac": "巴尼亚卢卡博拉茨",
 "Sarajevo": "萨拉热窝",
 "Qarabag": "卡拉巴赫",
 "Qarabağ": "卡拉巴赫",
 "Neftchi": "内夫特奇",
 "Dinamo Tbilisi": "第比利斯迪纳摩",
 "Kairat": "阿拉木图凯拉特",
 "Astana": "阿斯塔纳",
 "Tobol": "托博尔",
 "Ordabasy": "奥尔达巴斯",
 "Dynamo Kyiv": "基辅迪纳摩",
 "Zorya": "卢甘斯克索尔亚",
 "Dnipro-1": "第聂伯1",
 "Kryvbas": "克里夫巴斯",
 "Polissya": "波利西亚",
 "Oleksandriya": "亚历山德里亚",
 "Vorskla": "沃尔斯克拉",
 "Rukh": "鲁赫",
 "Karpaty": "喀尔巴阡",
 "BATE": "鲍里索夫",
 "Dinamo Minsk": "明斯克迪纳摩",
 "Neman": "涅曼",
 "Torpedo Zhodino": "日季诺鱼雷",
 "Vitebsk": "维捷布斯克",
 "Riga": "里加",
 "RFS": "里加足球学校",
 "Auda": "奥达",
 "Flora": "塔林弗洛拉",
 "Levadia": "塔林莱瓦迪亚",
 "Paide": "派德",
 "Zalgiris": "扎尔吉里斯",
 "Žalgiris": "扎尔吉里斯",
 "Kauno Zalgiris": "考纳斯扎尔吉里斯",
 "Derry City": "德里城",
 "Shamrock Rovers": "沙姆洛克流浪",
 "Shelbourne": "谢尔本",
 "St Patricks": "圣帕特里克竞技",
 "St Patrick's Athletic": "圣帕特里克竞技",
 "Larne": "拉恩",
 "Linfield": "林菲尔德",
 "Crusaders": "十字军",
 "Cliftonville": "克利夫顿维尔",
 "TNS": "新圣徒",
 "Bala Town": "巴拉城",
 "Connah's Quay": "康纳斯码头",
 "Penybont": "彭尼邦特",
 "Haverfordwest": "哈弗福德韦斯特",
 "Hearts": "哈茨",
 "Hibernian": "希伯尼安",
 "Aberdeen": "阿伯丁",
 "Dundee Utd": "邓迪联",
 "Dundee United": "邓迪联",
 "Dundee": "邓迪",
 "Motherwell": "马瑟韦尔",
 "Kilmarnock": "基尔马诺克",
 "St Mirren": "圣米伦",
 "Falkirk": "福尔柯克",
 "Livingston": "利文斯顿",
 "Ross County": "罗斯郡",
 "St Johnstone": "圣约翰斯通",
 "Albania": "阿尔巴尼亚",
 "Austria": "奥地利",
 "Belgium": "比利时",
 "Croatia": "克罗地亚",
 "Czechia": "捷克",
 "Czech Republic": "捷克",
 "Denmark": "丹麦",
 "England": "英格兰",
 "France": "法国",
 "Georgia": "格鲁吉亚",
 "Germany": "德国",
 "Hungary": "匈牙利",
 "Italy": "意大利",
 "Netherlands": "荷兰",
 "Poland": "波兰",
 "Portugal": "葡萄牙",
 "Romania": "罗马尼亚",
 "Scotland": "苏格兰",
 "Serbia": "塞尔维亚",
 "Slovakia": "斯洛伐克",
 "Slovenia": "斯洛文尼亚",
 "Spain": "西班牙",
 "Switzerland": "瑞士",
 "Türkiye": "土耳其",
 "Turkey": "土耳其",
 "Ukraine": "乌克兰",
 "Algeria": "阿尔及利亚",
 "Argentina": "阿根廷",
 "Australia": "澳大利亚",
 "Bosnia-Herz": "波黑",
 "Bosnia and Herzegovina": "波黑",
 "Bosnia-Herzegovina": "波黑",
 "Brazil": "巴西",
 "Canada": "加拿大",
 "Cape Verde": "佛得角",
 "Colombia": "哥伦比亚",
 "Congo DR": "刚果民主共和国",
 "DR Congo": "刚果民主共和国",
 "Congo": "刚果共和国",
 "Curaçao": "库拉索",
 "Curacao": "库拉索",
 "Ecuador": "厄瓜多尔",
 "Egypt": "埃及",
 "Ghana": "加纳",
 "Haiti": "海地",
 "Iran": "伊朗",
 "IR Iran": "伊朗",
 "Iraq": "伊拉克",
 "Ivory Coast": "科特迪瓦",
 "Côte d'Ivoire": "科特迪瓦",
 "Japan": "日本",
 "Jordan": "约旦",
 "Mexico": "墨西哥",
 "Morocco": "摩洛哥",
 "New Zealand": "新西兰",
 "Norway": "挪威",
 "Panama": "巴拿马",
 "Paraguay": "巴拉圭",
 "Qatar": "卡塔尔",
 "Saudi Arabia": "沙特阿拉伯",
 "Senegal": "塞内加尔",
 "South Africa": "南非",
 "South Korea": "韩国",
 "Korea Republic": "韩国",
 "Sweden": "瑞典",
 "Tunisia": "突尼斯",
 "USA": "美国",
 "United States": "美国",
 "Uruguay": "乌拉圭",
 "Uzbekistan": "乌兹别克斯坦",
 "Wales": "威尔士",
 "Ireland": "爱尔兰",
 "Republic of Ireland": "爱尔兰",
 "Northern Ireland": "北爱尔兰",
 "Iceland": "冰岛",
 "Finland": "芬兰",
 "Greece": "希腊",
 "Bulgaria": "保加利亚",
 "North Macedonia": "北马其顿",
 "Montenegro": "黑山",
 "Kosovo": "科索沃",
 "Lithuania": "立陶宛",
 "Latvia": "拉脱维亚",
 "Estonia": "爱沙尼亚",
 "Belarus": "白俄罗斯",
 "Moldova": "摩尔多瓦",
 "Kazakhstan": "哈萨克斯坦",
 "Azerbaijan": "阿塞拜疆",
 "Armenia": "亚美尼亚",
 "Cyprus": "塞浦路斯",
 "Israel": "以色列",
 "Luxembourg": "卢森堡",
 "Malta": "马耳他",
 "Faroe Islands": "法罗群岛",
 "Gibraltar": "直布罗陀",
 "Liechtenstein": "列支敦士登",
 "San Marino": "圣马力诺",
 "Russia": "俄罗斯",
 "China": "中国",
 "India": "印度",
 "Thailand": "泰国",
 "Vietnam": "越南",
 "Indonesia": "印度尼西亚",
 "Malaysia": "马来西亚",
 "Philippines": "菲律宾",
 "Singapore": "新加坡",
 "Hong Kong": "中国香港",
 "Chinese Taipei": "中国台北",
 "North Korea": "朝鲜",
 "Korea DPR": "朝鲜",
 "UAE": "阿联酋",
 "United Arab Emirates": "阿联酋",
 "Oman": "阿曼",
 "Bahrain": "巴林",
 "Kuwait": "科威特",
 "Lebanon": "黎巴嫩",
 "Syria": "叙利亚",
 "Palestine": "巴勒斯坦",
 "Yemen": "也门",
 "Kyrgyzstan": "吉尔吉斯斯坦",
 "Tajikistan": "塔吉克斯坦",
 "Turkmenistan": "土库曼斯坦",
 "Afghanistan": "阿富汗",
 "Nepal": "尼泊尔",
 "Bangladesh": "孟加拉国",
 "Sri Lanka": "斯里兰卡",
 "Maldives": "马尔代夫",
 "Myanmar": "缅甸",
 "Cambodia": "柬埔寨",
 "Laos": "老挝",
 "Brunei": "文莱",
 "Mongolia": "蒙古",
 "Guam": "关岛",
 "Peru": "秘鲁",
 "Chile": "智利",
 "Venezuela": "委内瑞拉",
 "Bolivia": "玻利维亚",
 "Jamaica": "牙买加",
 "Honduras": "洪都拉斯",
 "Costa Rica": "哥斯达黎加",
 "El Salvador": "萨尔瓦多",
 "Guatemala": "危地马拉",
 "Trinidad and Tobago": "特立尼达和多巴哥",
 "Cuba": "古巴",
 "Dominican Republic": "多米尼加共和国",
 "Nicaragua": "尼加拉瓜",
 "Suriname": "苏里南",
 "Guyana": "圭亚那",
 "Cameroon": "喀麦隆",
 "Nigeria": "尼日利亚",
 "Mali": "马里",
 "Burkina Faso": "布基纳法索",
 "Guinea": "几内亚",
 "Zambia": "赞比亚",
 "Angola": "安哥拉",
 "Mozambique": "莫桑比克",
 "Tanzania": "坦桑尼亚",
 "Uganda": "乌干达",
 "Kenya": "肯尼亚",
 "Ethiopia": "埃塞俄比亚",
 "Gabon": "加蓬",
 "Benin": "贝宁",
 "Togo": "多哥",
 "Zimbabwe": "津巴布韦",
 "Namibia": "纳米比亚",
 "Botswana": "博茨瓦纳",
 "Madagascar": "马达加斯加",
 "Comoros": "科摩罗",
 "Equatorial Guinea": "赤道几内亚",
 "Mauritania": "毛里塔尼亚",
 "Libya": "利比亚",
 "Sudan": "苏丹",
 "Gambia": "冈比亚",
 "Sierra Leone": "塞拉利昂",
 "Liberia": "利比里亚",
 "Niger": "尼日尔",
 "Chad": "乍得",
 "Malawi": "马拉维",
 "Rwanda": "卢旺达",
 "Burundi": "布隆迪",
 "Somalia": "索马里",
 "Djibouti": "吉布提",
 "Eritrea": "厄立特里亚",
 "Central African Republic": "中非共和国",
 "South Sudan": "南苏丹",
 "Lesotho": "莱索托",
 "Eswatini": "斯威士兰",
 "Mauritius": "毛里求斯",
 "Seychelles": "塞舌尔",
 "Fiji": "斐济",
 "Solomon Islands": "所罗门群岛",
 "Papua New Guinea": "巴布亚新几内亚",
 "Tahiti": "塔希提",
 "Vanuatu": "瓦努阿图",
 "New Caledonia": "新喀里多尼亚",
 "Samoa": "萨摩亚",
 "Tonga": "汤加",
 "TBD": "待定"
}


def team_zh(name):
    name = (name or "").strip()
    if name in TEAM_ZH:
        return TEAM_ZH[name]
    m = re.match(r"Group ([A-Z]) Winner$", name, re.I)
    if m:
        return f"{m.group(1)}组第一"
    m = re.match(r"Group ([A-Z]) (?:Runner-?Up|2nd Place)$", name, re.I)
    if m:
        return f"{m.group(1)}组第二"
    m = re.match(r"Group ([A-Z]) (?:3rd Place|Third Place)$", name, re.I)
    if m:
        return f"{m.group(1)}组第三"
    m = re.match(r"Winner (?:of )?(?:Match )?(\d+)$", name, re.I)
    if m:
        return f"第{m.group(1)}场胜者"
    m = re.match(r"Loser (?:of )?(?:Match )?(\d+)$", name, re.I)
    if m:
        return f"第{m.group(1)}场负者"
    return name


def group_zh(name):
    m = re.match(r"Group ([A-Z])$", (name or "").strip(), re.I)
    if m:
        return f"{m.group(1)}组"
    if re.match(r"League Phase$", (name or "").strip(), re.I):
        return "联赛阶段"
    if re.match(r"Group Stage$", (name or "").strip(), re.I):
        return "小组赛"
    return name or ""


STATUS_ZH = {
    "FT": "已结束", "HT": "中场休息", "AET": "加时结束", "Pen": "点球",
    "Scheduled": "未开始", "Postponed": "已延期",
    "Canceled": "已取消", "Cancelled": "已取消",
}

POSITION_ZH = {
    "G": "门将", "GK": "门将", "D": "后卫", "DF": "后卫", "LB": "左后卫",
    "RB": "右后卫", "CB": "中后卫", "CD": "中后卫", "CD-L": "左中卫",
    "CD-R": "右中卫", "LCB": "左中卫", "RCB": "右中卫", "LWB": "左翼卫",
    "RWB": "右翼卫", "SUB": "", "DM": "后腰", "CDM": "后腰", "DM-L": "左后腰",
    "DM-R": "右后腰", "M": "中场", "MF": "中场", "CM": "中前卫",
    "CM-L": "左中前卫", "CM-R": "右中前卫", "LM": "左前卫", "RM": "右前卫",
    "AM": "前腰", "CAM": "前腰", "AM-L": "左前腰", "AM-R": "右前腰",
    "AM-C": "前腰", "F": "前锋", "FW": "前锋", "ST": "中锋", "CF": "中锋",
    "LW": "左边锋", "RW": "右边锋", "LF": "左前锋", "RF": "右前锋", "SS": "影锋",
}

EVENT_TYPE_ZH = {
    "Goal": "进球", "Own Goal": "乌龙球", "Penalty - Scored": "点球进球",
    "Penalty - Missed": "点球罚失", "Penalty - Saved": "点球被扑",
    "Yellow Card": "黄牌", "Red Card": "红牌", "Second Yellow Card": "两黄变一红",
    "Substitution": "换人", "Kickoff": "开球", "Halftime": "半场结束",
    "Start 2nd Half": "下半场开始", "End Regular Time": "全场结束",
    "Start Extra Time": "加时开始", "End Extra Time": "加时结束",
    "Penalty Shootout": "点球大战", "VAR": "VAR", "VAR Decision": "VAR判定",
    "Injury": "受伤", "Offside": "越位",
}

TEAM_STAT_LABELS = [
    ("possessionPct", "控球率", "pct"), ("totalShots", "射门", ""),
    ("shotsOnTarget", "射正", ""), ("shotPct", "射正率", "fraction"),
    ("blockedShots", "被封堵射门", ""), ("wonCorners", "角球", ""),
    ("offsides", "越位", ""), ("foulsCommitted", "犯规", ""),
    ("yellowCards", "黄牌", ""), ("redCards", "红牌", ""),
    ("saves", "扑救", ""), ("penaltyKickShots", "点球", ""),
    ("penaltyKickGoals", "点球进球", ""), ("accuratePasses", "成功传球", ""),
    ("totalPasses", "传球总数", ""), ("passPct", "传球成功率", "fraction"),
    ("accurateCrosses", "成功传中", ""), ("totalCrosses", "传中总数", ""),
    ("crossPct", "传中成功率", "fraction"), ("accurateLongBalls", "成功长传", ""),
    ("totalLongBalls", "长传总数", ""), ("longballPct", "长传成功率", "fraction"),
    ("effectiveTackles", "成功抢断", ""), ("totalTackles", "抢断总数", ""),
    ("tacklePct", "抢断成功率", "fraction"), ("interceptions", "拦截", ""),
    ("effectiveClearance", "成功解围", ""), ("totalClearance", "解围总数", ""),
]

BEST_LABELS = {
    "totalShots": "射门最多", "accuratePasses": "成功传球最多",
    "defensiveInterventions": "防守贡献最多", "saves": "扑救最多",
    "totalGoals": "进球最多", "goalAssists": "助攻最多",
}

# 进球集锦：联赛 B站官方账号（杯赛为版权方/哔哩哔哩足球赛事账号），与空间一致。
# YouTube 内嵌在用户网络被判机器人弹登录页，故集锦只用 B站官方内嵌播放。
HIGHLIGHT_CHANNELS = {
    "英超": {"mids": [1488532268], "name": "英超联赛（B站官方）",
             "keywords": ["英超集锦", "英超联赛 进球合集"], "only": None},
    "西甲": {"mids": [1796971060], "name": "LALIGA西甲联赛（B站官方）",
             "keywords": ["西甲集锦", "西甲 全场集锦"], "only": None},
    "意甲": {"mids": [3546670369344247], "name": "意甲联赛SerieA（B站官方）",
             "keywords": ["意甲集锦", "意甲 全场次集锦"], "only": None},
    "德甲": {"mids": [3494353567746383], "name": "德国足球甲级联赛（B站官方）",
             "keywords": ["德甲集锦", "德甲 精华集锦"], "only": None},
    "法甲": {"mids": [1019332016], "name": "法国足球甲级联赛（B站官方）",
             "keywords": ["法甲集锦", "法甲 进球集锦"], "only": None},
    "欧冠": {"mids": [1965062979, 1665228366], "name": "爱奇艺体育 / 哔哩哔哩足球赛事（B站）",
             "keywords": ["欧冠集锦", "欧冠 全场集锦"], "only": r"欧冠"},
    "欧联": {"mids": [1965062979, 1665228366], "name": "爱奇艺体育 / 哔哩哔哩足球赛事（B站）",
             "keywords": ["欧联杯集锦", "欧联 全场集锦"], "only": r"欧联"},
    "欧洲杯": {"mids": [1965062979, 1665228366, 320563481],
               "name": "爱奇艺体育 / 哔哩哔哩足球赛事（B站）",
               "keywords": ["欧洲杯集锦", "欧洲杯 全场集锦"], "only": r"欧洲杯|欧锦赛"},
    "世界杯": {"mids": [320563481, 1665228366, 414615582],
               "name": "央视网体育 / 哔哩哔哩足球赛事（B站）",
               "keywords": ["世界杯集锦", "世界杯 全场集锦"], "only": r"世界杯"},
}
HIGHLIGHT_TITLE_RE = re.compile(r"集锦|合集|精华|全场|进球")
HIGHLIGHT_EXCLUDE_RE = re.compile(r"个人集锦|模拟|游戏|FM\d|经典|怀旧|十佳|TOP", re.I)
BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def espn_json(url):
    return json.loads(http_get(url, timeout=25, retries=1).decode("utf-8", "ignore"))


def stat_map(raw):
    out = {}
    for s in raw or []:
        if isinstance(s, dict) and s.get("name"):
            out[s["name"]] = str(s.get("displayValue", ""))
    return out


def as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def date_param(offset_days):
    d = datetime.now(timezone.utc) + timedelta(days=offset_days)
    return d.strftime("%Y%m%d")


def parse_scoreboard(board):
    """ESPN scoreboard → 比赛列表（原始英文名，中文在写文件时套字典）。"""
    matches = []
    for ev in (board or {}).get("events", []) or []:
        comps = ev.get("competitions") or []
        comp = comps[0] if comps else {}
        status_type = ((comp.get("status") or {}).get("type") or {})
        competitors = comp.get("competitors") or []
        home = next((c for c in competitors if c.get("homeAway") == "home"),
                    competitors[0] if competitors else {})
        away = next((c for c in competitors if c.get("homeAway") == "away"),
                    competitors[1] if len(competitors) > 1 else {})
        def side(c):
            team = c.get("team") or {}
            return {
                "nameEn": team.get("shortDisplayName") or team.get("displayName") or "",
                "displayEn": team.get("displayName") or "",
                "logo": team.get("logo") or None,
                "score": as_int(c.get("score")) if status_type.get("state") != "pre" else None,
                "teamId": str(team.get("id") or ""),
            }
        goals = []
        away_id = str(((away.get("team") or {}).get("id")) or "")
        for d in comp.get("details") or []:
            if not d.get("scoringPlay") or d.get("shootout"):
                continue
            athletes = d.get("athletesInvolved") or []
            scorer = athletes[0].get("displayName", "") if athletes else ""
            goals.append({
                "clock": ((d.get("clock") or {}).get("displayValue") or ""),
                "scorerEn": scorer,
                "side": "away" if str(((d.get("team") or {}).get("id")) or "") == away_id else "home",
                "kind": "乌龙球" if d.get("ownGoal") else "点球" if d.get("penaltyKick") else "进球",
            })
        matches.append({
            "eventId": str(ev.get("id") or ""),
            "kickoff": ev.get("date") or "",
            "state": status_type.get("state") or "pre",
            "statusText": STATUS_ZH.get(
                (status_type.get("shortDetail") or status_type.get("description") or "").strip(),
                status_type.get("shortDetail") or status_type.get("description") or ""),
            "home": side(home), "away": side(away), "goals": goals,
        })
    return [m for m in matches if m["eventId"] and m["kickoff"]]


def fetch_league_raw(slug, name, code):
    """一个联赛的全部原始数据：积分榜、赛程窗口、本轮、球员榜、集锦视频、比赛详情。"""
    base = "https://site.api.espn.com/apis"
    raw = {"slug": slug, "name": name, "code": code}

    def _standings():
        data = espn_json(f"{base}/v2/sports/soccer/{code}/standings")
        groups = []
        children = data.get("children") or []
        for child in children:
            entries = ((child.get("standings") or {}).get("entries") or [])
            rows = []
            for i, entry in enumerate(entries):
                team = entry.get("team") or {}
                stats = {s.get("name"): s for s in entry.get("stats") or []}
                def num(key):
                    s = stats.get(key) or {}
                    return as_int(s.get("displayValue", s.get("value", 0)))
                logos = team.get("logos") or []
                rows.append({
                    "rank": i + 1,
                    "teamEn": team.get("shortDisplayName") or team.get("displayName") or "",
                    "logo": (logos[0].get("href") if logos else None),
                    "played": num("gamesPlayed"), "wins": num("wins"),
                    "ties": num("ties"), "losses": num("losses"),
                    "goalsFor": num("pointsFor"), "goalsAgainst": num("pointsAgainst"),
                    "goalDiff": num("pointDifferential"), "points": num("points"),
                })
            groups.append({
                "name": group_zh(child.get("name") or "") if len(children) > 1 else "",
                "rows": rows,
            })
        return groups

    def _board(offset):
        try:
            return parse_scoreboard(espn_json(
                f"{base}/site/v2/sports/soccer/{code}/scoreboard"
                f"?dates={date_param(offset)}&limit=50"))
        except Exception:  # noqa: BLE001 - 单日失败跳过
            return []

    def _players():
        data = espn_json(f"{base}/site/v2/sports/soccer/{code}/statistics")
        season_en = ((data.get("season") or {}).get("displayName") or "")
        m = re.match(r"^\d{4}(?:-\d{2})?", season_en)
        season = f"{m.group(0)} {name}" if m else name
        out = {"season": season, "goals": [], "assists": []}
        for cat in data.get("stats") or []:
            kind = {"goalsLeaders": "goals", "assistsLeaders": "assists"}.get(cat.get("name"))
            if not kind:
                continue
            for i, leader in enumerate((cat.get("leaders") or [])[:30]):
                athlete = leader.get("athlete") or {}
                if not athlete.get("displayName"):
                    continue
                stats = stat_map(athlete.get("statistics"))
                team = athlete.get("team") or {}
                logos = team.get("logos") or []
                out[kind].append({
                    "rank": i + 1,
                    "playerEn": athlete.get("displayName"),
                    "jersey": str(athlete.get("jersey") or ""),
                    "teamEn": team.get("displayName") or "",
                    "logo": (logos[0].get("href") if logos else None),
                    "played": as_int(stats.get("appearances", 0)),
                    "goals": as_int(stats.get("totalGoals", 0)),
                    "assists": as_int(stats.get("goalAssists", 0)),
                })
        return out

    with ThreadPoolExecutor(max_workers=8) as pool:
        standings_f = pool.submit(_standings)
        players_f = pool.submit(_players)
        board_fs = {off: pool.submit(_board, off) for off in range(-20, 6)}
        try:
            raw["standings"] = standings_f.result()
        except Exception as e:  # noqa: BLE001
            log(f"  {name}积分榜拉取失败，保留旧文件: {e}")
            raw["standings"] = None
        try:
            raw["players"] = players_f.result()
        except Exception as e:  # noqa: BLE001
            log(f"  {name}球员数据拉取失败，保留旧文件: {e}")
            raw["players"] = None
        boards = {off: f.result() for off, f in board_fs.items()}

    # 赛程窗口：昨天到未来 5 天
    fixtures = {}
    for off in range(-1, 6):
        for m in boards.get(off, []):
            fixtures[m["eventId"]] = m
    raw["fixtures"] = sorted(fixtures.values(), key=lambda m: m["kickoff"])

    # 本轮：最近 21 天内已结束/进行中、距最新一场 4 天内的比赛（冬歇期显示最近一轮）
    played = {}
    for off in range(-20, 1):
        for m in boards.get(off, []):
            if m["state"] in ("post", "in"):
                played[m["eventId"]] = m
    played = sorted(played.values(), key=lambda m: m["kickoff"], reverse=True)
    if played:
        latest = parse_date(played[0]["kickoff"])
        window = [m for m in played
                  if latest and parse_date(m["kickoff"])
                  and (latest - parse_date(m["kickoff"])).days <= 4][:14]
        raw["round"] = sorted(window, key=lambda m: m["kickoff"])
    else:
        raw["round"] = []

    raw["videos"] = fetch_highlight_videos(name)
    raw["details"] = fetch_match_details(raw)
    return raw


def fetch_highlight_videos(league_name):
    channel = HIGHLIGHT_CHANNELS.get(league_name)
    if not channel:
        return []
    headers = {"User-Agent": BILI_UA, "Referer": "https://search.bilibili.com/"}
    # 搜索接口对机房 IP 风控（412），带 buvid cookie 可过（2026-12-28 实测）
    try:
        req = urllib.request.Request(
            "https://api.bilibili.com/x/frontend/finger/spi", headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            spi = (json.loads(resp.read().decode("utf-8", "ignore")).get("data") or {})
        if spi.get("b_3"):
            headers["Cookie"] = f"buvid3={spi['b_3']}; buvid4={spi.get('b_4', '')}"
    except Exception:  # noqa: BLE001 - 无 cookie 也试着搜
        pass
    cutoff = time.time() - 45 * 86400
    by_bvid = {}
    for keyword in channel["keywords"]:
        time.sleep(0.7)  # 搜索接口连发会 412，间隔发
        try:
            url = ("https://api.bilibili.com/x/web-interface/search/type"
                   "?search_type=video&order=pubdate&page=1&keyword="
                   + urllib.parse.quote(keyword))
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            result = ((data.get("data") or {}).get("result") or [])
        except Exception as e:  # noqa: BLE001
            log(f"  {league_name}集锦搜索失败（{keyword}）: {e}")
            continue
        for item in result:
            bvid = item.get("bvid") or ""
            title = strip_html(item.get("title") or "")
            pubdate = as_int(item.get("pubdate"))
            if not re.match(r"^BV[0-9A-Za-z]+$", bvid) or not title:
                continue
            if as_int(item.get("mid")) not in channel["mids"]:
                continue
            if pubdate < cutoff:
                continue
            if not HIGHLIGHT_TITLE_RE.search(title) or HIGHLIGHT_EXCLUDE_RE.search(title):
                continue
            if channel["only"] and not re.search(channel["only"], title):
                continue
            if any(kw in title.lower() for kw in BLOCK_KEYWORDS):
                continue
            pic = (item.get("pic") or "").strip()
            by_bvid[bvid] = {
                "bvid": bvid,
                "title": title,
                "cover": ("https:" + pic) if pic.startswith("//") else (pic or None),
                "author": strip_html(item.get("author") or ""),
                "duration": str(item.get("duration") or ""),
                "publishedAt": datetime.fromtimestamp(
                    pubdate, tz=timezone.utc).isoformat(),
                "url": f"https://www.bilibili.com/video/{bvid}",
                "embedUrl": ("https://player.bilibili.com/player.html"
                             f"?bvid={bvid}&page=1&autoplay=0&danmaku=0&high_quality=1"),
            }
    return sorted(by_bvid.values(),
                  key=lambda v: v["publishedAt"], reverse=True)[:8]


def fetch_match_details(raw):
    """赛程窗口内已结束/进行中 + 未来 2 天开赛的比赛详情原始 summary。"""
    now = datetime.now(timezone.utc)
    wanted = []
    for m in raw["fixtures"]:
        kickoff = parse_date(m["kickoff"])
        if not kickoff:
            continue
        if m["state"] == "pre" and (kickoff - now).days > 2:
            continue
        wanted.append(m)
    wanted = wanted[:20]
    code = raw["code"]

    def _summary(m):
        try:
            data = espn_json(
                "https://site.api.espn.com/apis/site/v2/sports/soccer/"
                f"{code}/summary?event={m['eventId']}")
            return m["eventId"], data
        except Exception as e:  # noqa: BLE001
            log(f"  {raw['name']}比赛详情拉取失败 {m['eventId']}: {e}")
            return m["eventId"], None

    details = {}
    if wanted:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for event_id, data in pool.map(_summary, wanted):
                if data:
                    details[event_id] = data
    return details


def collect_player_names(raw_leagues):
    names = set()
    for raw in raw_leagues:
        if raw.get("players"):
            for kind in ("goals", "assists"):
                for row in raw["players"][kind]:
                    names.add(row["playerEn"])
        for m in raw.get("round", []):
            for g in m["goals"]:
                if g["scorerEn"]:
                    names.add(g["scorerEn"])
        for summary in raw.get("details", {}).values():
            for roster in summary.get("rosters") or []:
                for p in roster.get("roster") or []:
                    name = ((p.get("athlete") or {}).get("displayName") or "")
                    if name:
                        names.add(name)
                    sub = (((p.get("subbedOutFor") or {}).get("athlete") or {})
                           .get("displayName") or "")
                    if sub:
                        names.add(sub)
            for ev in summary.get("keyEvents") or []:
                for part in ev.get("participants") or []:
                    name = ((part.get("athlete") or {}).get("displayName") or "")
                    if name:
                        names.add(name)
            for team_leaders in summary.get("leaders") or []:
                for cat in team_leaders.get("leaders") or []:
                    leaders = cat.get("leaders") or []
                    if leaders:
                        name = ((leaders[0].get("athlete") or {})
                                .get("displayName") or "")
                        if name:
                            names.add(name)
    return sorted(names)


def build_match_detail(raw, event_id, summary, name_zh):
    comp = ((summary.get("header") or {}).get("competitions") or [{}])[0]
    competitors = comp.get("competitors") or []
    home_c = next((c for c in competitors if c.get("homeAway") == "home"),
                  competitors[0] if competitors else {})
    away_c = next((c for c in competitors if c.get("homeAway") == "away"),
                  competitors[1] if len(competitors) > 1 else {})
    status_type = ((comp.get("status") or {}).get("type") or {})
    state = status_type.get("state") or "pre"

    def short(c):
        team = c.get("team") or {}
        return team.get("shortDisplayName") or team.get("displayName") or ""

    def side(c):
        team = c.get("team") or {}
        logos = team.get("logos") or []
        return {
            "nameZh": team_zh(short(c)), "nameEn": short(c),
            "logo": team.get("logo") or (logos[0].get("href") if logos else None),
            "score": None if state == "pre" else as_int(c.get("score")),
            "linescores": [as_int((l or {}).get("displayValue"))
                           for l in c.get("linescores") or []],
        }

    home_en, away_en = short(home_c), short(away_c)
    box_teams = ((summary.get("boxscore") or {}).get("teams") or [])

    def box_for(en, display):
        for t in box_teams:
            name = ((t.get("team") or {}).get("displayName") or "")
            if name in (en, display):
                return stat_map(t.get("statistics"))
        return {}

    home_stats = box_for(home_en, ((home_c.get("team") or {}).get("displayName") or ""))
    away_stats = box_for(away_en, ((away_c.get("team") or {}).get("displayName") or ""))
    team_stats = []
    for key, label, fmt in TEAM_STAT_LABELS:
        if key not in home_stats or key not in away_stats:
            continue
        hv, av = home_stats[key], away_stats[key]
        try:
            hn, an = float(hv), float(av)
        except ValueError:
            hn = an = 0.0
        def fmt_value(v, n):
            if fmt == "pct":
                return f"{v}%"
            if fmt == "fraction":
                return f"{round(n * 100)}%"
            return v
        team_stats.append({
            "label": label, "home": fmt_value(hv, hn), "away": fmt_value(av, an),
            "homePct": round(hn / (hn + an) * 100) if hn + an > 0 else 50,
        })

    events = []
    for ev in summary.get("keyEvents") or []:
        type_en = ((ev.get("type") or {}).get("text") or "")
        if not type_en:
            continue
        players_en = [((p.get("athlete") or {}).get("displayName") or "")
                      for p in ev.get("participants") or []]
        players_en = [p for p in players_en if p]
        events.append({
            "clock": ((ev.get("clock") or {}).get("displayValue") or ""),
            "type": EVENT_TYPE_ZH.get(type_en, type_en),
            "teamZh": team_zh(((ev.get("team") or {}).get("displayName") or "")),
            "playersZh": [name_zh(p) for p in players_en],
            "playersEn": players_en,
        })

    best = []
    for team_leaders in summary.get("leaders") or []:
        items = []
        for cat in team_leaders.get("leaders") or []:
            leaders = cat.get("leaders") or []
            if not leaders:
                continue
            top = leaders[0]
            player = ((top.get("athlete") or {}).get("displayName") or "")
            if not player:
                continue
            items.append({
                "label": BEST_LABELS.get(cat.get("name"),
                                         cat.get("displayName") or cat.get("name") or ""),
                "playerZh": name_zh(player), "playerEn": player,
                "value": str(top.get("displayValue") or ""),
            })
        if items:
            best.append({
                "teamZh": team_zh(((team_leaders.get("team") or {})
                                   .get("displayName") or "")),
                "items": items,
            })

    rosters = []
    for roster in summary.get("rosters") or []:
        players = []
        for p in roster.get("roster") or []:
            name_en = ((p.get("athlete") or {}).get("displayName") or "")
            if not name_en:
                continue
            stats = stat_map(p.get("stats"))
            def num(key):
                return as_int(stats.get(key, 0))
            sub_for = (((p.get("subbedOutFor") or {}).get("athlete") or {})
                       .get("displayName") or "")
            abbr = ((p.get("position") or {}).get("abbreviation") or "")
            players.append({
                "nameZh": name_zh(name_en), "nameEn": name_en,
                "jersey": str(p.get("jersey") or ""),
                "position": POSITION_ZH.get(abbr, POSITION_ZH.get(abbr.split("-")[0], abbr)),
                "starter": bool(p.get("starter")),
                "subbedIn": bool(p.get("subbedIn")),
                "subbedOut": bool(p.get("subbedOut")),
                "subForZh": name_zh(sub_for) if sub_for else "",
                "goals": num("totalGoals"), "assists": num("goalAssists"),
                "shots": num("totalShots"), "shotsOnTarget": num("shotsOnTarget"),
                "fouls": num("foulsCommitted"), "foulsSuffered": num("foulsSuffered"),
                "offsides": num("offsides"), "yellow": num("yellowCards"),
                "red": num("redCards"), "saves": num("saves"),
                "goalsConceded": num("goalsConceded"), "ownGoals": num("ownGoals"),
                "appearances": num("appearances"),
            })
        if players:
            rosters.append({
                "teamZh": team_zh(((roster.get("team") or {})
                                   .get("displayName") or "")),
                "formation": roster.get("formation") or "",
                "players": players,
            })

    form = []
    for team_form in summary.get("lastFiveGames") or []:
        games = []
        for g in team_form.get("events") or []:
            result = {"W": "胜", "D": "平", "L": "负"}.get(
                g.get("gameResult") or "", g.get("gameResult") or "")
            games.append({
                "date": g.get("gameDate") or "",
                "opponentZh": team_zh(((g.get("opponent") or {})
                                       .get("displayName") or "")),
                "score": str(g.get("score") or ""), "result": result,
                "home": g.get("atVs") == "vs",
            })
        if games:
            form.append({
                "teamZh": team_zh(((team_form.get("team") or {})
                                   .get("displayName") or "")),
                "games": games,
            })

    head_to_head = []
    series = (summary.get("seasonseries") or [{}])[0]
    for e in series.get("events") or []:
        comps = e.get("competitors") or []
        h = next((c for c in comps if c.get("homeAway") == "home"),
                 comps[0] if comps else {})
        a = next((c for c in comps if c.get("homeAway") == "away"),
                 comps[1] if len(comps) > 1 else {})
        home_name = ((h.get("team") or {}).get("displayName") or "")
        away_name = ((a.get("team") or {}).get("displayName") or "")
        if home_name and away_name:
            head_to_head.append({
                "date": e.get("date") or "",
                "homeZh": team_zh(home_name), "awayZh": team_zh(away_name),
                "homeScore": str(h.get("score") or ""),
                "awayScore": str(a.get("score") or ""),
            })

    commentary = [{
        "clock": ((c.get("time") or {}).get("displayValue") or ""),
        "text": c.get("text") or "",
    } for c in (summary.get("commentary") or []) if c.get("text")][:160]

    game_info = summary.get("gameInfo") or {}
    venue = game_info.get("venue") or {}
    address = venue.get("address") or {}
    return {
        "league": raw["name"], "leagueSlug": raw["slug"],
        "eventId": event_id, "kickoff": comp.get("date") or "",
        "state": state,
        "statusText": STATUS_ZH.get(
            (status_type.get("shortDetail") or status_type.get("description") or "").strip(),
            status_type.get("shortDetail") or status_type.get("description") or ""),
        "venue": venue.get("fullName") or "",
        "city": " · ".join(x for x in [address.get("city"), address.get("country")] if x),
        "attendance": game_info.get("attendance"),
        "home": side(home_c), "away": side(away_c),
        "events": events, "teamStats": team_stats, "best": best,
        "rosters": rosters, "form": form, "headToHead": head_to_head,
        "commentary": commentary,
    }


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def side_json(side):
    return {
        "nameZh": team_zh(side["nameEn"]), "nameEn": side["nameEn"],
        "logo": side["logo"], "score": side["score"],
    }


def generate_data_files(translator, base_url, now):
    """生成 feeds/data/ 下全部 JSON；单联赛/单文件失败保留旧文件。返回统计。"""
    generated_at = now.isoformat()
    with ThreadPoolExecutor(max_workers=3) as pool:
        raw_leagues = list(pool.map(
            lambda league: fetch_league_raw(*league), LEAGUES))

    # 球员名统一翻译（缓存命中不耗额度；额度耗尽时保留英文名，下轮补译）
    names = collect_player_names(raw_leagues)
    name_cache = {}
    for name in names:
        name_cache[name] = translator.translate_name(name)
    def name_zh(name):
        name = (name or "").strip()
        return name_cache.get(name, name)
    translated_names = sum(1 for k, v in name_cache.items() if v != k)
    log(f"球员名：共 {len(names)} 个，已译中文 {translated_names} 个")

    stats = {}
    index_leagues = []
    for raw in raw_leagues:
        slug, name, code = raw["slug"], raw["name"], raw["code"]
        league_dir = DATA_DIR / slug
        detail_ids = set(raw.get("details", {}).keys())

        fixtures = [{
            "eventId": m["eventId"], "kickoff": m["kickoff"],
            "state": m["state"], "statusText": m["statusText"],
            "home": side_json(m["home"]), "away": side_json(m["away"]),
            "detailPath": (f"data/{slug}/matches/{m['eventId']}.json"
                           if m["eventId"] in detail_ids else None),
        } for m in raw["fixtures"]]
        write_json(league_dir / "fixtures.json", {
            "league": name, "leagueSlug": slug, "leagueCode": code,
            "generatedAt": generated_at, "matches": fixtures,
        })

        if raw.get("standings") is not None:
            write_json(league_dir / "standings.json", {
                "league": name, "leagueSlug": slug, "leagueCode": code,
                "generatedAt": generated_at,
                "groups": [{
                    "name": g["name"],
                    "rows": [dict(row, teamZh=team_zh(row["teamEn"]))
                             for row in g["rows"]],
                } for g in raw["standings"]],
            })

        if raw.get("players") is not None:
            def leader_rows(rows):
                return [{
                    "rank": r["rank"], "playerZh": name_zh(r["playerEn"]),
                    "playerEn": r["playerEn"], "jersey": r["jersey"],
                    "teamZh": team_zh(r["teamEn"]), "teamEn": r["teamEn"],
                    "logo": r["logo"], "played": r["played"],
                    "goals": r["goals"], "assists": r["assists"],
                } for r in rows]
            write_json(league_dir / "players.json", {
                "league": name, "leagueSlug": slug, "leagueCode": code,
                "season": raw["players"]["season"],
                "generatedAt": generated_at,
                "goals": leader_rows(raw["players"]["goals"]),
                "assists": leader_rows(raw["players"]["assists"]),
            })

        videos = raw.get("videos") or []
        # 与上一轮合并去重：B站搜索本轮被风控/波动时不清空、不变少
        old = read_json(league_dir / "highlights.json") or {}
        merged = {v["bvid"]: v for v in (old.get("videos") or []) if v.get("bvid")}
        for v in videos:
            merged[v["bvid"]] = v
        cutoff = (now - timedelta(days=45)).isoformat()
        videos = sorted(
            (v for v in merged.values() if v.get("publishedAt", "") >= cutoff),
            key=lambda v: v.get("publishedAt", ""), reverse=True)[:8]
        round_matches = [{
            "eventId": m["eventId"], "kickoff": m["kickoff"],
            "state": m["state"],
            "homeZh": team_zh(m["home"]["nameEn"]), "homeEn": m["home"]["nameEn"],
            "awayZh": team_zh(m["away"]["nameEn"]), "awayEn": m["away"]["nameEn"],
            "homeLogo": m["home"]["logo"], "awayLogo": m["away"]["logo"],
            "homeScore": m["home"]["score"], "awayScore": m["away"]["score"],
            "goals": [{
                "clock": g["clock"], "scorerZh": name_zh(g["scorerEn"]),
                "scorerEn": g["scorerEn"], "side": g["side"], "kind": g["kind"],
            } for g in m["goals"]],
        } for m in raw.get("round", [])]
        write_json(league_dir / "highlights.json", {
            "league": name, "leagueSlug": slug, "leagueCode": code,
            "generatedAt": generated_at,
            "channelName": HIGHLIGHT_CHANNELS[name]["name"],
            "videos": videos,
            "round": {
                "totalGoals": sum(len(m["goals"]) for m in round_matches),
                "matches": round_matches,
            },
        })

        matches_dir = league_dir / "matches"
        matches_dir.mkdir(parents=True, exist_ok=True)
        for event_id, summary in raw.get("details", {}).items():
            detail = build_match_detail(raw, event_id, summary, name_zh)
            detail["generatedAt"] = generated_at
            write_json(matches_dir / f"{event_id}.json", detail)
        # 清掉已滚出赛程窗口的旧详情，避免仓库无限膨胀
        for old_file in matches_dir.glob("*.json"):
            if old_file.stem not in detail_ids:
                old_file.unlink()

        stats[name] = {
            "fixtures": len(fixtures),
            "standingsGroups": len(raw.get("standings") or []),
            "players": (len(raw["players"]["goals"]) + len(raw["players"]["assists"])
                        if raw.get("players") else 0),
            "highlightVideos": len(videos),
            "roundMatches": len(round_matches),
            "matchDetails": len(detail_ids),
        }
        log(f"data/{slug}/（{name}）: 赛程 {len(fixtures)} 场，集锦视频 {len(videos)} 条，"
            f"本轮 {len(round_matches)} 场，比赛详情 {len(detail_ids)} 份")
        index_leagues.append({
            "slug": slug, "name": name, "code": code,
            "files": {
                "fixtures": f"data/{slug}/fixtures.json",
                "standings": f"data/{slug}/standings.json",
                "players": f"data/{slug}/players.json",
                "highlights": f"data/{slug}/highlights.json",
                "matchDetailPattern": f"data/{slug}/matches/{{eventId}}.json",
            },
        })

    write_json(DATA_DIR / "index.json", {
        "generatedAt": generated_at,
        "timezone": "Asia/Shanghai",
        "updateCadence": "每3小时（北京时间 07/10/13/16/19/22/01/04 点）",
        "baseUrl": base_url,
        "news": {
            "description": "新闻 RSS（完整中文正文）",
            "feeds": [{"slug": slug, "name": name, "path": f"{slug}.xml",
                       "url": f"{base_url}/{slug}.xml"}
                      for slug, name, _ in CATEGORIES],
            "opml": {"path": "football.opml", "url": f"{base_url}/football.opml"},
        },
        "leagues": index_leagues,
    })
    return stats


# ---------------------------------------------------------------- 主流程

def main():
    now = datetime.now(CST)
    base_url = os.environ.get(
        "FEED_BASE_URL",
        "https://raw.githubusercontent.com/OWNER/REPO/main/feeds").rstrip("/")
    skip_news = os.environ.get("SKIP_NEWS") == "1"
    skip_data = os.environ.get("SKIP_DATA") == "1"
    translator = Translator()
    mode = "DeepL + Google + MyMemory" if translator.deepl_key else "Google + MyMemory"
    log(f"翻译模式：{mode}（缓存已有 {len(translator.cache)} 条）")
    stats = {"generated_at": now.isoformat()}

    if not skip_news:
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
            it["body_zh"] = ""

        # 翻译：先全部标题，再摘要（额度有限时优先保证标题是中文）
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

        # 完整中文正文：只处理会进任一 feed 的条目（全部前 200 + 各分类前 100 的并集）
        feed_items = {}
        for slug, _name, _desc in CATEGORIES:
            if slug == "all":
                chosen = deduped[:FEED_LIMIT["all"]]
            else:
                chosen = [it for it in deduped if slug in it["cats"]][:DEFAULT_LIMIT]
            for it in chosen:
                feed_items[it["link"]] = it
        body_cache = BodyCache()
        full, summary_only = fill_bodies(
            sorted(feed_items.values(),
                   key=lambda it: it["pub"] or datetime.min.replace(tzinfo=timezone.utc),
                   reverse=True),
            translator, body_cache)
        translator.save_cache()
        log(f"中文正文：全文 {full} 条，摘要兜底 {summary_only} 条"
            f"（正文缓存共 {len(body_cache.cache)} 条）")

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

        (FEEDS_DIR / "football.opml").write_text(
            build_opml(base_url, now), encoding="utf-8")
        stats.update({
            "sources": source_stats,
            "raw": total_raw, "blocked_chinese_football": blocked,
            "after_dedup": len(deduped),
            "bodies": {"full_chinese": full, "summary_fallback": summary_only},
            "feeds": {CAT_NAME[s]: counts[s] for s, _, _ in CATEGORIES},
        })
        log("新闻完成：11 个完整中文 RSS + OPML 已写入 feeds/")

    if not skip_data:
        stats["data"] = generate_data_files(translator, base_url, now)
        translator.save_cache()
        log("数据完成：feeds/data/ 下按联赛 JSON 已写入")

    stats["translation"] = {
        "mode": mode, "new": translator.success,
        "cache_hits": translator.cache_hits,
        "kept_original": translator.failed,
        "quota_exhausted": translator.quota_exhausted,
        "calls": translator.calls,
    }
    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    (FEEDS_DIR / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    log("全部完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
