"""重建创业板50（399673）2014~2020 历史成分。

数据来源：国证指数官网公告（``www.cnindex.com.cn``）的「深证系列指数样本调整名单」
xlsx 与创业板50 专项公告 pdf。做法是以时间轴中 2020 年之后的官方成分为锚点，
按每期公告的调入 / 调出向前回滚，逐期还原 50 只成分。

用法::

    PYTHONPATH=src python scripts/rebuild_cyb50_history.py list     # 只枚举公告标题
    PYTHONPATH=src python scripts/rebuild_cyb50_history.py collect  # 抓取并解析全部附件
    PYTHONPATH=src python scripts/rebuild_cyb50_history.py build    # 反向回滚并输出预览
    PYTHONPATH=src python scripts/rebuild_cyb50_history.py build 2020-12-14  # 换锚点试跑

``collect`` / ``build`` 只读 ``data_cache``，结果写到临时目录（``cyb50_batches.json`` /
``cyb50_preview.json``），不改写成分时间轴。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
MEMBERSHIP = ROOT / "data_cache" / "cyb50_membership.json"
BASE = "https://www.cnindex.com.cn"
INDEX_CODE = "399673"
INDEX_SIZE = 50
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

#: 抓取年份区间（含首尾）；2021 年用于校验 2020-06 之后的批次
YEARS = range(2013, 2022)

#: 回滚起点与终点（时间轴中该期之后的成分准确）
ANCHOR_DATE = "2020-06-15"
START_DATE = "2014-06-06"

_TMP = Path(tempfile.gettempdir())
BATCHES_FILE = _TMP / "cyb50_batches.json"
PREVIEW_FILE = _TMP / "cyb50_preview.json"
ATTACH_CACHE = _TMP / "cyb50_attachments"


# --------------------------------------------------------------------------- 抓取
def fetch(url: str, *, timeout: int = 30, retries: int = 3) -> bytes:
    """下载 url，失败按指数退避重试；全部失败时抛异常。"""

    last: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers=_UA)
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read()
        except Exception as exc:  # noqa: BLE001 - 网络抖动重试
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下载失败 {url}: {last}")


def fetch_text(url: str) -> str:
    return fetch(url).decode("utf-8", "ignore")


def notice_links(year: int) -> list[tuple[str, str]]:
    """某年公告列表页中的 (相对链接, 标题)。"""

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for page in range(0, 30):
        name = "index.html" if page == 0 else f"index_{page}.html"
        url = f"{BASE}/zh_information/notices_news/{year}/{name}"
        try:
            html = fetch_text(url)
        except Exception:  # noqa: BLE001 - 翻页到底
            break
        found = re.findall(
            r'href="\./(\d{6}/t\d{8}_\d+\.html[^"]*)"[^>]*>(.*?)</a>', html, re.S
        )
        new = 0
        for rel, inner in found:
            if rel in seen:
                continue
            seen.add(rel)
            title = re.sub(r"<[^>]+>", "", inner)
            title = re.sub(r"\s+", " ", title).strip()
            out.append((rel, title))
            new += 1
        if not new:
            break
    return out


def _links_from_html(page: str, html: str) -> list[str]:
    links = re.findall(r'(?:href|src)="([^"]+\.(?:xlsx|xls|pdf))"', html, re.I)
    return [urljoin(page, link) for link in links]


def notice_content(year: int, rel: str) -> tuple[list[str], str]:
    """公告详情页的 (附件绝对地址, 正文纯文本)；页面下线时返回空。"""

    page = f"{BASE}/zh_information/notices_news/{year}/{rel}"
    try:
        html = fetch_text(page)
    except Exception:  # noqa: BLE001 - 个别公告已下线
        return [], ""
    body = re.sub(r"<[^>]+>", " ", html)
    return _links_from_html(page, html), re.sub(r"\s+", " ", body)


def attachment_links(year: int, rel: str) -> list[str]:
    """公告详情页里的 xlsx / pdf 附件绝对地址（含 href 与 embed src）。"""

    return notice_content(year, rel)[0]


# --------------------------------------------------------------------------- 解析
def parse_xlsx(data: bytes) -> list[tuple[str, str, str]]:
    """解析样本调整名单，返回 399673 的 (证券代码, 简称, 调整类型)。"""

    frames = pd.read_excel(io.BytesIO(data), header=None, dtype=str)
    if isinstance(frames, dict):
        frames = pd.concat(frames.values(), ignore_index=True)
    rows: list[tuple[str, str, str]] = []
    header_row = None
    for position, row in frames.iterrows():
        values = [str(v) for v in row.tolist()]
        if any("指数代码" in v for v in values) and any("证券代码" in v for v in values):
            header_row = position
            header = values
            break
    if header_row is None:
        return rows
    index_col = next(i for i, v in enumerate(header) if "指数代码" in v)
    code_col = next(i for i, v in enumerate(header) if "证券代码" in v)
    name_col = next((i for i, v in enumerate(header) if "证券简称" in v), None)
    kind_col = next(
        (i for i, v in enumerate(header) if "调整类型" in v or "方式" in v), None
    )
    for _, row in frames.iloc[header_row + 1 :].iterrows():
        cells = [str(v) for v in row.tolist()]
        if str(cells[index_col]).strip().zfill(6) != INDEX_CODE:
            continue
        code = str(cells[code_col]).strip().zfill(6)
        if not re.fullmatch(r"\d{6}", code):
            continue
        name = cells[name_col].strip() if name_col is not None else ""
        kind = cells[kind_col].strip() if kind_col is not None else ""
        rows.append((code, name, kind))
    return rows


def pdf_text(data: bytes) -> str:
    """把 pdf 逐页转成文本；pdfplumber 缺失时返回空串。"""

    try:
        import pdfplumber
    except ImportError:
        return ""
    parts: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    return "\n".join(parts)


#: 创业板50 段落标题（避免把创业板指数的名单混进来）
_SECTION = re.compile(r"创业板\s*50.{0,6}样本(股)?调整名单")
_SECTION_END = re.compile(r"特此公告|^附|其他指数|调整名单$")


def _pdf_section(text: str) -> list[str]:
    """截取 pdf 文本中创业板50 的调整名单段落。"""

    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _SECTION.search(line)), None)
    if start is None:
        return []
    body: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if _SECTION_END.search(stripped) or _SECTION.search(stripped):
            break
        body.append(stripped)
    return body


#: 一行四列：调入代码 调入简称 调出代码 调出简称
_ROW4 = re.compile(r"^(\d{6})\s+(.*?)\s+(\d{6})\s*(\D.*)?$")
#: 只有一列（单边调整）
_ROW2 = re.compile(r"^(\d{6})\s+(\D.*)$")


def _pdf_rows(text: str) -> list[tuple[str, str, str]]:
    """把 pdf 名单段落解析成 (代码, 简称, 调入/调出)。"""

    body = _pdf_section(text)
    if not body:
        return _legacy_pdf_rows(text)
    rows: list[tuple[str, str, str]] = []
    for line in body:
        if re.match(r"^证券代码", line) or "样本" in line and "名单" in line:
            continue
        match = _ROW4.match(line)
        if match and match.group(3):
            rows.append((match.group(1), match.group(2).strip(), "调入"))
            rows.append((match.group(3), (match.group(4) or "").strip(), "调出"))
            continue
        match = _ROW2.match(line)
        if match:
            rows.append((match.group(1), match.group(2).strip(), "调入"))
    return rows


#: 旧版 pdf（2017~2018）文本层只保留代码，段落标题只剩一个「50」
_LEGACY_PAIR = re.compile(r"^(\d{6})\s+(\d{6})$")


def _legacy_pdf_rows(text: str) -> list[tuple[str, str, str]]:
    """旧版 pdf 缺简称与表头时：取最后一个独立「50」标记之后的纯代码对。"""

    if not re.search(r"创业板\s*50", text):  # 只处理创业板50 专项公告
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    marker = [i for i, line in enumerate(lines) if line == "50"]
    if not marker:
        return []
    pairs: list[tuple[str, str]] = []
    started = False
    for line in lines[marker[-1] + 1 :]:
        match = _LEGACY_PAIR.match(line)
        if not match:
            if started:  # 名单段落已结束
                break
            continue  # 跳过段落标题（往往只剩「指数公告 Announcement」）
        started = True
        pairs.append((match.group(1), match.group(2)))
    if not 1 <= len(pairs) <= 10:  # 单次调样不超过 10%
        return []
    rows: list[tuple[str, str, str]] = []
    for plus, minus in pairs:
        rows.append((plus, "", "调入"))
        rows.append((minus, "", "调出"))
    return rows


def _legacy_period(text: str) -> tuple[int, int] | None:
    """旧版 pdf 首页只有「YYYY MM」这样的年月标记。"""

    for line in text.splitlines():
        match = re.match(r"^\s*(\d{4})\s+(\d{1,2})(?:\s+50)?\s*$", line)
        if match:
            month = int(match.group(2))
            if 1 <= month <= 12:
                return int(match.group(1)), month
    return None


def parse_pdf(data: bytes) -> list[tuple[str, str, str]]:
    """从创业板50 专项公告 pdf 中抽取调入 / 调出（依赖 pdfplumber）。"""

    return _pdf_rows(pdf_text(data))


def effective_date(text: str) -> str:
    """从公告正文抓取实施日期：优先「实施 / 生效」附近的日期。"""

    flat = re.sub(r"\s+", "", text)
    hits = list(re.finditer(r"(\d{4})年(\d{1,2})月(\d{1,2})日", flat))
    if not hits:
        return ""
    preferred = [
        match for match in hits if re.search(r"(实施|生效|调整)", flat[max(0, match.start() - 30) : match.start()])
    ]
    for match in preferred or hits:
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            continue
    return ""


def month_hint(text: str) -> tuple[int, int] | None:
    """正文里「YYYY 年 M 月的第一个交易日」这类只给年月的表述。"""

    flat = re.sub(r"\s+", "", text)
    match = re.search(r"(\d{4})年(\d{1,2})月(?=[^。]{0,12}(?:交易日|实施))", flat)
    if not match:
        return None
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return int(match.group(1)), month


# --------------------------------------------------------------------------- 生效日
def _first_trading_day(calendar, year: int, month: int) -> date | None:
    day = date(year, month, 1)
    for _ in range(31):
        try:
            if calendar.is_trading_day(day):
                return day
        except Exception:  # noqa: BLE001 - 日历不可用时按工作日
            if day.weekday() < 5:
                return day
        day += timedelta(days=1)
    return None


def _second_friday_next(calendar, year: int, month: int) -> date | None:
    day = date(year, month, 1)
    fridays: list[date] = []
    while day.month == month:
        if day.weekday() == 4:
            fridays.append(day)
        day += timedelta(days=1)
    if len(fridays) < 2:
        return None
    cursor = fridays[1] + timedelta(days=1)
    for _ in range(10):
        try:
            if calendar.is_trading_day(cursor):
                return cursor
        except Exception:  # noqa: BLE001
            if cursor.weekday() < 5:
                return cursor
        cursor += timedelta(days=1)
    return None


def title_period(title: str) -> tuple[int, int] | None:
    """标题里的调整期别：(YYYYMM) 或 (YYYY.MM)。"""

    match = re.search(r"[（(]\s*(\d{4})\s*[.\-年]?\s*(\d{1,2})\s*[）)]", title)
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return year, month


def official_effective(year: int, month: int, calendar) -> date | None:
    """按官方调样规则把期别换算成实施日。

    1/4/7/10 月（2019 年以前）：当月首个交易日；
    6/12 月（2019 年起）：第二个星期五的下一交易日。
    """

    if month in (1, 4, 7, 10):
        return _first_trading_day(calendar, year, month)
    if month in (6, 12):
        return _second_friday_next(calendar, year, month)
    return None


def infer_effective(
    text: str,
    title: str,
    published: str,
    calendar,
    *,
    legacy_text: str = "",
) -> tuple[str, str]:
    """推断生效日与来源：正文明确日期 > 正文年月 > 标题期别 > 旧版 pdf 年月标记。"""

    def usable(day: str) -> bool:
        return bool(day) and (not published or day > published)

    for label, source in (("pdf", legacy_text), ("notice", text)):
        if not source:
            continue
        day = effective_date(source)
        if usable(day):
            return day, label
        period = month_hint(source)
        if period:
            day_obj = official_effective(period[0], period[1], calendar)
            if day_obj is not None and usable(day_obj.isoformat()):
                return day_obj.isoformat(), label + "-month"
    period = title_period(title)
    label = "title"
    if period is None:
        period, label = _legacy_period(legacy_text), "pdf-month"
    if period:
        day_obj = official_effective(period[0], period[1], calendar)
        if day_obj is not None and usable(day_obj.isoformat()):
            return day_obj.isoformat(), label
    return "", ""


def _published(rel: str) -> str:
    match = re.search(r"t(\d{4})(\d{2})(\d{2})_", rel)
    if not match:
        return ""
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def _get_calendar():
    sys.path.insert(0, str(ROOT / "src"))
    from quant_trader.data.trade_calendar import TradeCalendar

    # 只读复用已有日历缓存，fetcher 置空避免回写 data_cache
    return TradeCalendar(ROOT / "data_cache", fetcher=lambda: None)


# --------------------------------------------------------------------------- collect
def _download(url: str) -> bytes:
    """带磁盘缓存的附件下载，避免重复抓取同一个文件。"""

    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    suffix = Path(url.split("?")[0]).suffix.lower() or ".bin"
    cached = ATTACH_CACHE / f"{key}{suffix}"
    if cached.exists():
        return cached.read_bytes()
    data = fetch(url)
    try:
        ATTACH_CACHE.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(data)
    except OSError:
        pass
    return data


def _pdf_text_cached(digest: str, data: bytes) -> str:
    """按内容哈希缓存 pdf 文本，重复 collect 时跳过耗时的文本抽取。"""

    path = ATTACH_CACHE / f"{digest}.txt"
    if path.exists():
        return path.read_text(encoding="utf-8")
    text = pdf_text(data)
    try:
        ATTACH_CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass
    return text


def _split(rows: list[tuple[str, str, str]]) -> tuple[list[str], list[str]]:
    plus = [
        code for code, _name, kind in rows if kind.strip() in {"+", "调入", "新增"}
    ]
    minus = [
        code for code, _name, kind in rows if kind.strip() in {"-", "调出", "剔除"}
    ]
    return plus, minus


def _notice_page(year: int, rel: str) -> tuple[list[str], str]:
    try:
        return notice_content(year, rel)
    except Exception:  # noqa: BLE001
        return [], ""


def collect() -> list[dict]:
    """遍历 2013~2021 年全部公告，解析所有附件中 399673 的调入 / 调出。"""

    calendar = _get_calendar()
    with ThreadPoolExecutor(max_workers=6) as pool:
        listed = list(pool.map(lambda year: (year, notice_links(year)), YEARS))

    jobs: list[tuple[int, str, str, str, str]] = []
    for year, links in listed:
        print(f"{year} 公告 {len(links)}", flush=True)
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = pool.map(lambda item: _notice_page(year, item[0]), links)
            for (rel, title), (links2, body) in zip(links, fetched):
                for link in links2:
                    jobs.append((year, rel, title, link, body))

    batches: list[dict] = []
    seen_files: set[str] = set()
    seen_hash: set[str] = set()
    for year, rel, title, link, body in jobs:
        if link in seen_files:
            continue
        seen_files.add(link)
        try:
            data = _download(link)
        except Exception:  # noqa: BLE001 - 单个附件失败不影响整体
            continue
        digest = hashlib.sha1(data).hexdigest()
        if digest in seen_hash:
            continue
        seen_hash.add(digest)
        lower = link.lower()
        text = ""
        try:
            if lower.endswith(("xlsx", "xls")):
                rows = parse_xlsx(data)
                kind = "xlsx"
            else:
                text = _pdf_text_cached(digest, data)
                rows = _pdf_rows(text)
                kind = "pdf"
        except Exception:  # noqa: BLE001 - 损坏附件
            continue
        if not rows:
            continue
        plus, minus = _split(rows)
        if not plus and not minus:
            continue
        published = _published(rel)
        effective, source = infer_effective(
            body, title, published, calendar, legacy_text=text if kind == "pdf" else ""
        )
        batches.append(
            {
                "year": year,
                "notice": rel,
                "title": title,
                "file": link,
                "kind": kind,
                "published": published,
                "effective": effective,
                "source": source,
                "plus": plus,
                "minus": minus,
            }
        )
        print(
            f"  {effective or '?'} {title[:30]} {kind} +{len(plus)} -{len(minus)}",
            flush=True,
        )

    batches.sort(key=lambda item: item["effective"] or item["published"])
    BATCHES_FILE.write_text(
        json.dumps(batches, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"批次 {len(batches)} -> {BATCHES_FILE}", flush=True)
    return batches


def load_batches() -> list[dict]:
    if not BATCHES_FILE.exists():
        return collect()
    return json.loads(BATCHES_FILE.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- build
def _expected_periods(calendar, end: str = ANCHOR_DATE) -> list[str]:
    """官方调样日程（2014-06 ~ end）。"""

    out: list[str] = []
    for year in range(2014, 2021):
        months = (1, 4, 7, 10) if year < 2019 else (6, 12)
        for month in months:
            day = official_effective(year, month, calendar)
            if day is None:
                continue
            if START_DATE <= day.isoformat() <= end:
                out.append(day.isoformat())
    return out


def _normalize(codes) -> set[str]:
    out: set[str] = set()
    for item in codes:
        text = str(item).strip()
        if not text:
            continue
        out.add(text if "." in text else f"{text}.SZ")
    return out


def build(anchor: str = ANCHOR_DATE) -> dict:
    """以时间轴 anchor 期为锚点，按生效日从近到远反向回滚。"""

    calendar = _get_calendar()
    timeline = json.loads(MEMBERSHIP.read_text(encoding="utf-8"))
    if anchor not in timeline:
        raise SystemExit(f"时间轴缺少锚点 {anchor}")

    batches = load_batches()
    warnings: list[str] = []
    by_date: dict[str, dict] = {}
    for batch in batches:
        effective = batch.get("effective") or ""
        if not effective:
            warnings.append(f"无生效日，已跳过：{batch['title'][:30]} {batch['file']}")
            continue
        if effective > anchor:
            continue
        if effective in by_date:
            old = by_date[effective]
            if batch["kind"] == "pdf" and old["kind"] != "pdf":
                by_date[effective] = batch
            warnings.append(
                f"{effective} 存在多条公告，取其一：{batch['title'][:24]} / {old['title'][:24]}"
            )
            continue
        by_date[effective] = batch

    expected = _expected_periods(calendar, anchor)
    current = _normalize(timeline[anchor])
    periods: dict[str, list[str]] = {anchor: sorted(current)}
    cursor = anchor
    unused: list[str] = []
    for effective in sorted(by_date, reverse=True):
        if effective > anchor:
            continue
        gap = [day for day in expected if effective < day < cursor]
        if gap:
            warnings.append(
                f"{gap[0]} 缺公告，回滚在 {cursor} 处中断（{gap[0]} 之后各期未重建）"
            )
            unused = [
                day for day in sorted(by_date, reverse=True) if day <= gap[0]
            ]
            break
        batch = by_date[effective]
        plus = _normalize(batch["plus"])
        minus = _normalize(batch["minus"])
        prev = (current - plus) | minus
        if len(prev) != INDEX_SIZE:
            extra = sorted(prev - current - minus)
            lost = sorted(current - plus - prev)
            warnings.append(
                f"{effective} 回滚后 {len(prev)} 只（+{len(plus)}/-{len(minus)}，"
                f"来源 {batch['title'][:28]}）"
            )
            keep_plus = sorted(plus - current)
            keep_minus = sorted(minus & current)
            if keep_plus:
                warnings.append(f"  调入但不在当期：{','.join(keep_plus[:12])}")
            if keep_minus:
                warnings.append(f"  调出但仍在当期：{','.join(keep_minus[:12])}")
            if extra:
                warnings.append(f"  回滚后多余 {len(extra)} 只：{','.join(extra[:12])}")
            if lost:
                warnings.append(f"  回滚后缺失 {len(lost)} 只：{','.join(lost[:12])}")
            unused = [day for day in sorted(by_date, reverse=True) if day <= effective]
            break
        current = prev
        periods[effective] = sorted(current)
        cursor = effective
        if effective <= START_DATE:
            break

    missing = [day for day in expected if day not in by_date]
    not_built = [day for day in expected if day not in periods]
    if missing:
        warnings.append(f"无公告或解析失败的期别（{len(missing)}）：{', '.join(missing)}")
    if not_built:
        warnings.append(f"因链路中断未回滚到的期别（{len(not_built)}）：{', '.join(not_built)}")
    if unused:
        warnings.append(f"因链路中断未使用的批次（{len(unused)}）：{', '.join(unused)}")

    preview = {
        "anchor": anchor,
        "periods": {key: periods[key] for key in sorted(periods, reverse=True)},
        "warnings": warnings,
        "missing_periods": missing,
        "not_rebuilt": not_built,
        "unused_batches": unused,
        "batches": [
            {
                "effective": item["effective"],
                "title": item["title"],
                "kind": item["kind"],
                "plus": item["plus"],
                "minus": item["minus"],
                "source": item["source"],
            }
            for item in sorted(by_date.values(), key=lambda i: i["effective"])
        ],
    }
    PREVIEW_FILE.write_text(
        json.dumps(preview, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    print(f"\n找到批次（{len(by_date)}）：")
    for item in sorted(by_date.values(), key=lambda i: i["effective"]):
        print(
            f"  {item['effective']} +{len(item['plus'])} -{len(item['minus'])} "
            f"{item['kind']} {item['title'][:34]}"
        )
    print(f"\n回滚结果（{len(periods)} 期）：")
    for key in sorted(periods, reverse=True):
        print(f"  {key} {len(periods[key]):>3} 只")
    for line in warnings:
        print("  !", line)
    print(f"预览 -> {PREVIEW_FILE}")
    return preview


# --------------------------------------------------------------------------- 基金持仓锚点
CNINFO = "http://www.cninfo.com.cn"
CNINFO_STATIC = "http://static.cninfo.com.cn"
FUND_CODE = "159949"
FUND_ORG_ID = "jjjl0000032"
PREVIEW_2016 = _TMP / "cyb50_preview_2016.json"

#: 需要的持仓锚点（华安创业板50ETF 定期报告的报告期末）
FUND_ANCHORS = ("2016-12-31", "2019-12-31", "2019-06-30")


def cninfo_query(searchkey: str, *, page_size: int = 30) -> list[dict]:
    """巨潮资讯基金公告检索，返回 [{title, url}]。"""

    import urllib.parse

    params = {
        "pageNum": "1",
        "pageSize": str(page_size),
        "column": "fund",
        "tabName": "fulltext",
        "plate": "",
        "stock": f"{FUND_CODE},{FUND_ORG_ID}",
        "searchkey": searchkey,
        "secid": "",
        "category": "",
        "trade": "",
        "seDate": "",
        "sortName": "",
        "sortType": "",
        "isHLtitle": "true",
    }
    body = urllib.parse.urlencode(params).encode()
    headers = dict(_UA)
    headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    headers["X-Requested-With"] = "XMLHttpRequest"
    last: Exception | None = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(
                CNINFO + "/new/hisAnnouncement/query", data=body, headers=headers
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except Exception as exc:  # noqa: BLE001 - 网络抖动重试
            last = exc
            time.sleep(1.5 * (attempt + 1))
    else:
        raise RuntimeError(f"巨潮检索失败: {last}")

    out: list[dict] = []
    for item in payload.get("announcements") or []:
        adjunct = item.get("adjunctUrl") or ""
        if not adjunct:
            continue
        title = re.sub(r"<[^>]+>", "", item.get("announcementTitle") or "").strip()
        out.append({"title": title, "url": f"{CNINFO_STATIC}/{adjunct}"})
    return out


def _report_period(title: str) -> str:
    """定期报告标题 → 报告期末日期。"""

    annual = re.search(r"(\d{4})年年度报告", title)
    if annual:
        return f"{annual.group(1)}-12-31"
    half = re.search(r"(\d{4})年半年度报告", title)
    if half:
        return f"{half.group(1)}-06-30"
    return ""


def fund_holdings(text: str) -> list[str]:
    """基金定期报告「期末…所有股票投资明细」表的全部股票代码。"""

    start = None
    for match in re.finditer(r"所有股票投资明细", text):
        window = text[match.start() : match.start() + 400]
        if "序号" in window and "股票代码" in window:
            start = match.start()
            break
    if start is None:
        return []
    lines = text[start:].splitlines()
    head = next((i for i, line in enumerate(lines) if "股票代码" in line), None)
    if head is None:
        return []
    codes: list[str] = []
    for line in lines[head + 1 :]:
        if re.match(r"^\s*8\.\d", line) or any(
            key in line for key in ("重大变动", "积极投资", "债券品种", "前五名")
        ):
            break
        match = re.match(r"^\s*\d{1,3}\s+(\d{6})\s+\D", line)
        if match:
            code = match.group(1) + ".SZ"
            if code not in codes:
                codes.append(code)
    return codes


def fetch_fund_anchors(wanted: tuple[str, ...] = FUND_ANCHORS) -> tuple[dict, dict]:
    """抓取基金定期报告，返回 ({报告期末: 代码}, {报告期末: 公告 url})。"""

    reports = cninfo_query("年度报告") + cninfo_query("半年度报告")
    anchors: dict[str, list[str]] = {}
    sources: dict[str, str] = {}
    for report in reports:
        if "摘要" in report["title"]:
            continue
        period = _report_period(report["title"])
        if period not in wanted or period in anchors:
            continue
        data = fetch(report["url"])
        codes = fund_holdings(_pdf_text_cached(hashlib.sha1(data).hexdigest(), data))
        if not codes:
            continue
        anchors[period] = codes
        sources[period] = report["url"]
        print(f"  持仓锚点 {period} {len(codes)} 只 <- {report['title'][:32]}", flush=True)
    return anchors, sources


#: 2016-12-31 持仓等于 2017-01-03 期；向前回滚得到 2016 年各期
ROLLBACK_2016 = (
    ("2017-01-03", "2016-10-10"),
    ("2016-10-10", "2016-07-01"),
    ("2016-07-01", "2016-04-01"),
    ("2016-04-01", "2016-01-04"),
)

#: 2017-01 之后按官方批次逐期正向推演
FORWARD_2016 = (
    "2017-04-05",
    "2017-07-03",
    "2017-10-09",
    "2018-01-02",
    "2018-04-02",
    "2018-07-02",
    "2018-10-08",
    "2019-01-02",
    "2019-06-17",
)


def _leg(by_date: dict, eff: str, warnings: list[str]) -> tuple[set[str], set[str]] | None:
    batch = by_date.get(eff)
    if not batch:
        warnings.append(f"{eff} 缺批次，重建中止")
        return None
    return _normalize(batch["plus"]), _normalize(batch["minus"])


def rebuild_2016() -> dict:
    """用基金持仓锚点重建 2016-01-04 ~ 2020-06-15 各期成分。"""

    warnings: list[str] = []
    timeline = json.loads(MEMBERSHIP.read_text(encoding="utf-8"))
    print("抓取基金定期报告…", flush=True)
    anchors, sources = fetch_fund_anchors()
    for period in FUND_ANCHORS:
        if period not in anchors:
            warnings.append(f"未取到 {period} 持仓")
    for period, codes in anchors.items():
        if len(codes) != INDEX_SIZE:
            warnings.append(f"{period} 持仓 {len(codes)} 只（非 50）")

    by_date: dict[str, dict] = {}
    for batch in load_batches():
        effective = batch.get("effective") or ""
        if effective and effective not in by_date:
            by_date[effective] = batch

    anchor16 = set(anchors.get("2016-12-31") or [])
    if not anchor16:
        raise SystemExit("缺少 2016-12-31 持仓锚点")

    periods: dict[str, list[str]] = {"2017-01-03": sorted(anchor16)}
    current = anchor16
    for batch_date, target in ROLLBACK_2016:
        leg = _leg(by_date, batch_date, warnings)
        if leg is None:
            break
        plus, minus = leg
        if plus - current:
            warnings.append(f"{batch_date} 反向回滚：调入不在当期 {sorted(plus - current)[:8]}")
            break
        if minus & current:
            warnings.append(f"{batch_date} 反向回滚：调出仍在当期 {sorted(minus & current)[:8]}")
            break
        previous = (current - plus) | minus
        if len(previous) != INDEX_SIZE:
            warnings.append(f"{batch_date} 反向回滚后 {len(previous)} 只，重建中止")
            break
        current = previous
        periods[target] = sorted(current)

    current = anchor16
    for effective in FORWARD_2016:
        leg = _leg(by_date, effective, warnings)
        if leg is None:
            break
        plus, minus = leg
        if plus & current:
            warnings.append(f"{effective} 正向推演：调入已在当期 {sorted(plus & current)[:8]}")
            break
        if minus - current:
            warnings.append(f"{effective} 正向推演：调出不在当期 {sorted(minus - current)[:8]}")
            break
        following = (current | plus) - minus
        if len(following) != INDEX_SIZE:
            warnings.append(f"{effective} 正向推演后 {len(following)} 只，重建中止")
            break
        current = following
        periods[effective] = sorted(current)

    inferred: dict[str, list[str]] = {}
    period_1906 = periods.get("2019-06-17")
    holding_1912 = set(anchors.get("2019-12-31") or [])
    if period_1906 and holding_1912:
        base = set(period_1906)
        inferred = {
            "effective": "2019-12-16",
            "plus": sorted(holding_1912 - base),
            "minus": sorted(base - holding_1912),
        }
        # 官方 2020-06 批次从时间轴 2020-06-15 反推的候选
        leg = _leg(by_date, "2020-06-15", warnings)
        candidate = None
        if leg is not None and ANCHOR_DATE in timeline:
            plus, minus = leg
            candidate = (_normalize(timeline[ANCHOR_DATE]) - plus) | minus
        if candidate is not None and candidate != holding_1912:
            warnings.append(
                "2020-06 批次反推的 2019-12-16 与 2019-12-31 持仓不一致："
                f"多 {sorted(candidate - holding_1912)[:8]} / 少 {sorted(holding_1912 - candidate)[:8]}"
            )
        if len(inferred["plus"]) != 5 or len(inferred["minus"]) != 5:
            warnings.append(
                f"反推的 2019-12 批次为 +{len(inferred['plus'])}/-{len(inferred['minus'])}，非 5/5"
            )
        periods["2019-12-16"] = sorted(holding_1912)
        if leg is not None:
            plus, minus = leg
            following = (holding_1912 | plus) - minus
            if len(following) != INDEX_SIZE:
                warnings.append(f"2019-12-16 + 2020-06 批次后 {len(following)} 只")
            else:
                periods["2020-06-15"] = sorted(following)
                official = _normalize(timeline.get(ANCHOR_DATE) or [])
                if official and official != following:
                    warnings.append(
                        "时间轴 2020-06-15 与重建结果不一致："
                        f"重建多 {sorted(following - official)[:8]} / 少 {sorted(official - following)[:8]}"
                    )

    holding_1906 = set(anchors.get("2019-06-30") or [])
    if holding_1906 and period_1906:
        if holding_1906 != set(period_1906):
            warnings.append(
                "2019-06-30 持仓与 2019-06-17 期不一致："
                f"持仓多 {sorted(holding_1906 - set(period_1906))[:8]} / 少 {sorted(set(period_1906) - holding_1906)[:8]}"
            )

    diffs: dict[str, dict] = {}
    for day, codes in periods.items():
        if day not in timeline:
            continue
        old = _normalize(timeline[day])
        new = set(codes)
        if old == new:
            continue
        diffs[day] = {
            "只数_旧": len(old),
            "只数_新": len(new),
            "新增": sorted(new - old),
            "剔除": sorted(old - new),
        }

    preview = {
        "anchor": {
            "fund": f"{FUND_CODE} 华安创业板50ETF",
            "periods": {day: sources.get(day, "") for day in sorted(anchors)},
            "counts": {day: len(codes) for day, codes in sorted(anchors.items())},
        },
        "periods": {day: periods[day] for day in sorted(periods)},
        "counts": {day: len(periods[day]) for day in sorted(periods)},
        "inferred_2019_12_batch": inferred,
        "diffs_vs_membership": diffs,
        "warnings": warnings,
    }
    PREVIEW_2016.write_text(
        json.dumps(preview, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    print("\n每期只数：")
    for day in sorted(periods):
        print(f"  {day} {len(periods[day]):>3} 只")
    if inferred:
        print(
            f"\n反推 2019-12 批次 +{len(inferred['plus'])}/-{len(inferred['minus'])}："
            f"调入 {inferred['plus']} 调出 {inferred['minus']}"
        )
    if diffs:
        print("\n与 data_cache 同日期差异：")
        for day in sorted(diffs):
            item = diffs[day]
            print(
                f"  {day} {item['只数_旧']}→{item['只数_新']} "
                f"+{','.join(x[:6] for x in item['新增'])} -{','.join(x[:6] for x in item['剔除'])}"
            )
    for line in warnings:
        print("  !", line)
    print(f"预览 -> {PREVIEW_2016}")
    return preview


# --------------------------------------------------------------------------- 入口
def main(action: str) -> None:
    if action == "list":
        for year in YEARS:
            links = notice_links(year)
            hits = [
                (rel, title)
                for rel, title in links
                if ("名单" in title or "创业板50" in title)
            ]
            print(year, "公告", len(links), "命中", len(hits))
            for rel, title in hits:
                print("   ", rel, title[:50])
        return
    if action == "collect":
        collect()
        return
    if action in {"rebuild2016", "2016"}:
        rebuild_2016()
        return
    build(sys.argv[2] if len(sys.argv) > 2 else ANCHOR_DATE)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "build")
