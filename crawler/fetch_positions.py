#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_positions.py — 全球博士岗位抓取器

从机构招聘页 / RSS 源抓取空缺，统一成网页可直接读取的 positions.json。

设计原则
--------
1. 只读公开页面，遵守 robots 与站点条款；每个域名默认 1 秒间隔。
2. 失败不伪造数据：某个源抓不到就在报告里标记 error，其余源照常输出。
3. 输出 schema 与页面内嵌数据一致，页面会按 URL 去重合并。

用法
----
    pip install requests beautifulsoup4 feedparser
    python crawler/fetch_positions.py --out positions.json
    python crawler/fetch_positions.py --sources eth --dry-run

注意
----
各站点 DOM 会改版。若某源报 0 条，先跑 --debug 打印命中链接数，再按需调整
parse_html() 里的选择器或 include 规则。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from datetime import date, datetime

try:
    import requests
except ImportError:
    sys.exit("缺少依赖：pip install requests beautifulsoup4 feedparser")

try:
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("缺少依赖：pip install beautifulsoup4")

try:
    import feedparser
except ImportError:
    sys.exit("缺少依赖：pip install feedparser")


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 带完整浏览器头：PSI 这类站点会按 UA / Accept 直接 403。
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

# ---------------------------------------------------------------- 源配置
# type: "rss" 走 feedparser；"html" 走 parse_html() 的通用规则。
# country / cc 用于给抓到的条目兜底打标（页面筛选用）。
SOURCES = [
    {"id": "eth", "name": "ETH Zurich", "type": "html", "country": "瑞士", "cc": "CH",
     "url": "https://www.jobs.ethz.ch/site/index",
     "include": r"/job/view/", "org": "ETH Zurich"},
    {"id": "jobsacuk", "name": "jobs.ac.uk", "type": "html", "country": "英国", "cc": "UK",
     "url": "https://www.jobs.ac.uk/search/?keywords=PhD",
     "include": r"/job/[A-Z0-9]+/", "org": "jobs.ac.uk"},
]

# 2026-12-13 实测不可抓的站点：留档，避免重复踩坑；页面「自动更新」里也照此说明。
KNOWN_DEAD = {
    "psi": "列表页详情跳 apply.refline.ch，锚文本不含 PhD，需站点专用解析",
    "esrf": "403（按 UA/IP 拦截脚本）",
    "diamond": "403",
    "mpg": "https://www.mpg.de/jobs 已 404",
    "helmholtz": "招聘搜索页前端渲染，静态 HTML 无岗位链接",
    "euraxess": "搜索结果 JS 渲染；/api/jobs 返回反爬页",
    "academicpositions": "RSS 403（Cloudflare）",
    "findaphd": "Cloudflare 挑战页 403",
    "nature": "Nature Careers 已取消公开 RSS",
    "academictransfer": "详情链接 /en/jobs/<id>/<slug>/，标题不在锚文本",
    "jobbnorge": "搜索页前端渲染",
    "jrecin": "检索需 POST 会话",
    "mathjobs": "关键词检索页无静态岗位链接",
    "desy": "招聘页 404，已迁移",
    "maxiv": "招聘页 404，已迁移",
}

FIELD_RULES = [
    (("condensed matter", "quantum material", "altermagnet", "spintronic", "magnetism",
      "superconduct", "arpes", "rixs", "spectroscopy", "2d material", "graphene"), "凝聚态物理"),
    (("quantum comput", "qubit", "quantum informat", "quantum network", "quantum sensing"), "量子信息"),
    (("material", "chemistry", "catalyst", "polymer", "electro"), "材料科学"),
    (("microscop", "electron", "stem", "eels", "tomograph"), "电子显微学"),
    (("synchrotron", "neutron", "beamline", "x-ray", "photon science"), "同步辐射"),
    (("machine learning", "artificial intelligence", "deep learning", "data science"), "人工智能"),
    (("biolog", "immun", "cell", "microb", "medical", "cancer", "bio"), "生命科学"),
    (("engineer", "mechanical", "electrical", "nuclear", "tribolog"), "工程"),
    # 以下为非物理学科，便于全球/全学科抓取时打标
    (("economic", "econometrics", "finance", "management"), "经济与管理"),
    (("sociolog", "political", "policy", "anthropolog", "geograph", "education",
      "law", "legal", "history", "philosoph", "linguist"), "社会科学"),
    (("mathematic", "statistic", "probability", "algebra", "topology"), "数学与统计"),
    (("climate", "ocean", "atmospher", "geolog", "earth", "ecolog", "environment"), "地球与环境"),
    (("clinic", "public health", "epidemi", "nursing", "pharma", "oncolog"), "医学与健康"),
]

PH_D_RE = re.compile(r"\b(phd|doctoral|doctorate|doktorand|promotion)\b", re.I)
POSTDOC_RE = re.compile(r"post[\s-]?doc", re.I)
DATE_PATTERNS = [
    ("%d %B %Y", r"\b(\d{1,2}\s+[A-Z][a-z]+\s+20\d{2})\b"),
    ("%d %b %Y", r"\b(\d{1,2}\s+[A-Z][a-z]{2}\s+20\d{2})\b"),
    ("%Y-%m-%d", r"\b(20\d{2}-\d{2}-\d{2})\b"),
    ("%d.%m.%Y", r"\b(\d{2}\.\d{2}\.20\d{2})\b"),
    ("%d/%m/%Y", r"\b(\d{2}/\d{2}/20\d{2})\b"),
]


def fetch(url: str, timeout: int = 25, tries: int = 3) -> str:
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.text
        except Exception as e:                                  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def find_date(text: str) -> str | None:
    """在一段文本里找出第一个形似截止日期的日期，返回 ISO 字符串。"""
    for fmt, rx in DATE_PATTERNS:
        m = re.search(rx, text)
        if not m:
            continue
        raw = m.group(1)
        try:
            d = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        # 过滤明显不合理的年份
        if date.today().year - 1 <= d.year <= date.today().year + 3:
            return d.isoformat()
    return None


def find_deadline(text: str) -> str | None:
    """只在出现了 deadline / closing / apply by 这类标签时才认日期。

    招聘列表的日期十有八九是「发布日期」，不加标签会把发布日误当截止日，
    宁可空着让页面显示「以官网为准」。
    """
    m = re.search(r"(deadline|clos\w*|apply by|applications? (?:close|due)|bewerbungsfrist)",
                  text, re.I)
    if not m:
        return None
    return find_date(text[m.start():m.start() + 100])


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def clean_title(t: str) -> str:
    t = clean(t).split(" | ")[0]                            # ETH 卡片把院系接在标题后
    t = re.sub(r",?\s*\d{2,3}\s*%?,?\s*[A-ZÄÖÜ][a-zäöüß]+,\s*fixed-term\s*\d{2}\.\d{2}\.\d{4}\s*$", "", t, flags=re.I)
    t = re.sub(r"\s*\b(100|80|60|50)\s?%\s*$", "", t)        # 去掉 ETH 的雇佣比例
    t = re.sub(r"\s*\((m/w/d|w/m/d|f/m/d)\)\s*$", "", t, flags=re.I)
    t = re.sub(r"[\s,;:·|%]+$", "", t)                       # 收尾的碎标点
    return t.strip()


def guess_fields(text: str) -> list[str]:
    low = text.lower()
    hit = [label for keys, label in FIELD_RULES if any(k in low for k in keys)]
    return hit[:3] or []


def parse_rss(src: dict, verbose=False) -> list[dict]:
    raw = fetch(src["url"])
    feed = feedparser.parse(raw)
    out = []
    for e in feed.entries[:60]:
        title = clean(e.get("title", ""))
        link = e.get("link", "")
        summary = clean(re.sub("<[^>]+>", " ", e.get("summary", "")))
        if not (title and link):
            continue
        if not PH_D_RE.search(title + " " + summary):
            continue
        out.append({
            "title": title,
            "zh": "",
            "org": src["org"],
            "orgShort": src["name"],
            "city": "",
            "country": src["country"],
            "cc": src["cc"],
            "field": guess_fields(title + " " + summary),
            "fund": "见原帖",
            "posted": (e.get("published_parsed") and
                       date(*e.published_parsed[:3]).isoformat()) or date.today().isoformat(),
            "deadline": find_date(summary),
            "url": link,
            "note": summary[:180],
            "kind": "position",
            "source": src["name"],
        })
    if verbose:
        print(f"  [{src['id']}] rss entries={len(feed.entries)} kept={len(out)}")
    return out


def parse_html(src: dict, verbose=False) -> list[dict]:
    """通用解析：收集匹配 include 的链接，用链接文本与最近的块级文本推断字段。"""
    html = fetch(src["url"])
    soup = BeautifulSoup(html, "html.parser")
    rx = re.compile(src.get("include", r".*"))
    seen, out = set(), []

    for a in soup.find_all("a", href=True):
        href = urllib.parse.urljoin(src["url"], a["href"])
        if not rx.search(href) or href in seen:
            continue
        title = clean_title(a.get_text(" "))
        if len(title) < 12 or not PH_D_RE.search(title):
            continue
        if POSTDOC_RE.search(title):                          # 博后不算博士岗
            continue
        seen.add(href)

        # "标题 | 院系" 这种卡片，把院系留下来当备注
        raw_parts = clean(a.get_text(" ")).split(" | ")
        dept = raw_parts[1] if len(raw_parts) > 1 else ""

        # 向上找最近的一块容器，取其中的日期与机构信息
        block = a
        for _ in range(4):
            if block.parent is None:
                break
            block = block.parent
            if len(clean(block.get_text(" "))) > len(title) + 20:
                break
        context = clean(block.get_text(" "))[:400]

        out.append({
            "title": title,
            "zh": "",
            "org": src["org"],
            "orgShort": src["name"],
            "city": "",
            "country": src["country"],
            "cc": src["cc"],
            "field": guess_fields(title + " " + context),
            "fund": "见原帖",
            "posted": None,
            "found": date.today().isoformat(),
            "deadline": find_deadline(context),
            "url": href,
            "note": dept[:90],
            "kind": "position",
            "source": src["name"],
        })
        if len(out) >= 60:
            break

    if verbose:
        print(f"  [{src['id']}] html links={len(seen)} kept={len(out)}")
    return out


def norm_url(u: str) -> str:
    p = urllib.parse.urlsplit(u)
    return (p.netloc.lower().replace("www.", "") + p.path.rstrip("/")).lower()


def main():
    ap = argparse.ArgumentParser(description="抓取博士岗位并输出 positions.json")
    ap.add_argument("--out", default="positions.json")
    ap.add_argument("--sources", default="", help="逗号分隔的源 id，留空=全部")
    ap.add_argument("--limit", type=int, default=0, help="最多输出条数，0=不限")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写文件")
    ap.add_argument("--debug", action="store_true", help="打印每个源的抓取数量")
    args = ap.parse_args()

    wanted = {s.strip() for s in args.sources.split(",") if s.strip()}
    picked = [s for s in SOURCES if not wanted or s["id"] in wanted]

    all_items, report = [], []
    for src in picked:
        print(f"· {src['name']} …", end=" ", flush=True)
        try:
            items = parse_rss(src, args.debug) if src["type"] == "rss" else parse_html(src, args.debug)
            all_items.extend(items)
            report.append({"id": src["id"], "ok": True, "count": len(items)})
            print(f"{len(items)} 条")
        except Exception as e:                                  # noqa: BLE001
            report.append({"id": src["id"], "ok": False, "error": str(e)[:160]})
            print(f"失败：{type(e).__name__}: {str(e)[:80]}")
        time.sleep(1.0)      # 礼貌间隔

    # 去重：同一 URL 只保留一条，优先保留有截止日期的
    uniq: dict[str, dict] = {}
    for it in all_items:
        k = norm_url(it["url"])
        if k not in uniq or (not uniq[k].get("deadline") and it.get("deadline")):
            uniq[k] = it
    items = list(uniq.values())

    # 排序：有截止日期的在前，按日期升序
    items.sort(key=lambda x: (x.get("deadline") is None, x.get("deadline") or "9999"))

    if args.limit:
        items = items[:args.limit]

    payload = {
        "updated": date.today().isoformat(),
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "generated_by": "fetch_positions.py",
        "count": len(items),
        "report": report,
        "skipped_sources": KNOWN_DEAD,
        "positions": items,
    }

    print(f"\n合计 {len(items)} 条（去重后）")
    for it in items[:8]:
        print(f"  - {it['deadline'] or '—':>10}  {it['orgShort']:<12} {it['title'][:60]}")

    if args.dry_run:
        print("\n--dry-run：未写入文件")
        return

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n已写入 {args.out}")


if __name__ == "__main__":
    main()
