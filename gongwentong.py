"""gongwentong (minimal): 深大公文通单文件无状态日报。

用法：
    python gongwentong.py daily [--date YYYY-MM-DD] [--no-deliver]
    python gongwentong.py keepalive [--alert-once]
    python gongwentong.py check [--test-delivery]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html as html_mod
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from dotenv import load_dotenv
from selectolax.lexbor import LexborHTMLParser

BASE_URL = "https://www1.szu.edu.cn/board/"
LISTING_URL = "https://www1.szu.edu.cn/board/infolist.asp"
UA = "gongwentong/0.2 (+personal notice digest)"
WEEK = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
BOARD_CANON = {"置顶": "置顶推荐", "教务": "教务教学", "科研": "科研动态", "行政": "党务行政",
               "学工": "学生工作", "会议": "会议通知", "讲座": "学术讲座", "生活": "校园生活"}

_EXPIRY_URL = ("caslogin.asp", "authserver", "login", "ticket=")
_LOGIN_TITLE = re.compile(r"<title[^>]*>\s*(?:深圳大学\s*[-—_·]?\s*)?统一身份认证(?:平台|系统)?\s*</title>", re.I)
_PASSWORD_INPUT = re.compile(r"""type=["']?password""", re.I)
_SCRIPT_TAG = re.compile(r"<(script|style)\b.*?</\1>", re.I | re.S)
_ECHO_RE = re.compile(r"(24小时内|1周内|1个月内|6个月内|20\d{2}年)(?:｜[^<>｜]{0,26}){0,3}?｜\s*共\s*(\d+)\s*条")
_DOC_HREF = re.compile(r"view\.asp\?id=(\d{5,})", re.I)
_DATE_CELL = re.compile(r"^\s*(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\s*$")
_UNIT_ONCLICK = re.compile(r"from_username\.value='([^']+)'")
_SITE_SUFFIX = re.compile(r"\s*[—–│｜\-|_]\s*(?:深圳大学内部网|校园公文通|深圳大学)\s*$")
_VIEWER_TRACE = re.compile(r"[（(]\s*[^（()）]{0,24}?\d{6,12}\s*\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T][\d:]+\s*浏览?\s*[)）]\s*")
_PERSONAL_LINK = re.compile(r"(<a[^>]*personalInfo[^>]*>)(.*?)(</a>)", re.I | re.S)
_NAME_ID_PAIR = re.compile(r"[\u4e00-\u9fff\u00b7]{2,4}\s*[（(]\s*\d{6,12}\s*[）)]")
_CHROME_IMG = re.compile(r"(?:^|/)(?:images?|icons?|img)/(?:attach|icon|logo|dot|spacer|btn|new|hot|top)\b", re.I)
_IMG_EXT = re.compile(r"\.(?:jpe?g|png|webp|bmp|gif)(\?|$)", re.I)
_ATT_EXT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps|ofd|txt)(\?|$)", re.I)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_URL_RE = re.compile(r"(https?://[^\s<>]+)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


class SessionExpired(RuntimeError):
    pass


class SiteMismatch(RuntimeError):
    pass


@dataclass
class Cfg:
    cookie: str = ""
    listing_url: str = LISTING_URL
    state_dir: Path = Path.home() / ".local/state/gongwentong"
    llm_base: str = ""
    llm_key: str = ""
    llm_model: str = ""
    llm_effort: str = ""
    send_to_llm: bool = False
    user_profile: str = ""
    quiet_if_empty: bool = False
    max_selected: int = 15
    max_body_chars: int = 1200
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""
    smtp_to: str = ""
    min_interval: float = 1.5
    cas_cookie: str = ""
    env_file: Path = Path(__file__).with_name(".env")

    @classmethod
    def from_env(cls) -> Cfg:
        env_path = Path(os.getenv("GWT_ENV_FILE") or str(Path(__file__).with_name(".env"))).expanduser()
        load_dotenv(env_path if env_path.exists() else None, override=False)
        g = lambda k, d="": os.getenv(k, d).strip()
        truthy = lambda k: g(k).lower() in {"1", "true", "yes", "on"}
        return cls(
            cookie=g("GWT_COOKIE"),
            listing_url=g("GWT_LISTING_URL", LISTING_URL),
            state_dir=Path(g("GWT_STATE_DIR") or str(Path.home() / ".local/state/gongwentong")).expanduser(),
            llm_base=g("GWT_LLM_BASE_URL").rstrip("/"),
            llm_key=g("GWT_LLM_API_KEY"),
            llm_model=g("GWT_LLM_MODEL"),
            llm_effort=g("GWT_LLM_REASONING_EFFORT"),
            send_to_llm=truthy("GWT_SEND_BODY_TO_LLM"),
            user_profile=g("GWT_USER_PROFILE"),
            quiet_if_empty=truthy("GWT_QUIET_IF_EMPTY"),
            max_selected=int(float(g("GWT_MAX_SELECTED", "15"))),
            max_body_chars=int(float(g("GWT_LLM_MAX_BODY_CHARS", "1200"))),
            smtp_host=g("GWT_SMTP_HOST"),
            smtp_port=int(float(g("GWT_SMTP_PORT", "465"))),
            smtp_user=g("GWT_SMTP_USER"),
            smtp_pass=g("GWT_SMTP_PASSWORD"),
            smtp_from=g("GWT_SMTP_FROM"),
            smtp_to=g("GWT_SMTP_TO"),
            min_interval=float(g("GWT_MIN_INTERVAL", "1.5")),
            cas_cookie=g("GWT_CAS_COOKIE"),
            env_file=env_path,
        )

    @property
    def llm_ok(self) -> bool:
        return bool(self.send_to_llm and self.llm_base and self.llm_key and self.llm_model)


# ------------------------------------------------------------------ HTTP & 解析
def _get(client: httpx.Client, url: str, base_host: str, *, wait: float = 0.0) -> tuple[int, str, bytes, str]:
    if wait > 0:
        time.sleep(wait)
    cur = url
    for _ in range(5):
        resp = client.get(cur)
        if 300 <= resp.status_code < 400 and (loc := resp.headers.get("location")):
            nxt = urljoin(str(resp.url), loc)
            if any(m in nxt.lower() for m in _EXPIRY_URL):
                raise SessionExpired(f"{cur} 被重定向到登录页 → {nxt}")
            if urlparse(nxt).netloc.lower() != base_host:
                raise RuntimeError(f"拒绝跨主机重定向：{cur} → {nxt}")
            cur = nxt
            continue
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype.startswith("image/"):
            return resp.status_code, ctype, resp.content, str(resp.url)
        html = resp.content.decode("gb18030", errors="replace")
        head = html[:6000]
        if _LOGIN_TITLE.search(head) or _PASSWORD_INPUT.search(head):
            raise SessionExpired(f"{cur} 返回 {resp.status_code} 但内容是登录页")
        return resp.status_code, ctype, html.encode("utf-8"), str(resp.url)
    raise RuntimeError(f"重定向过多：{url}")


def _redact_html(html: str) -> str:
    cleaned = _PERSONAL_LINK.sub(lambda m: re.sub(r'''\s+title=["'][^"']*["']''', ' title="[redacted]"', m.group(1), flags=re.I) + "[redacted]" + m.group(3), html)
    return _VIEWER_TRACE.sub("", cleaned)


def parse_listing(html: str, base_url: str) -> tuple[list[dict], int | None, int]:
    """返回 (公文列表, 页头回显总数, 含重复/缺日期的总公文行数)。"""
    m = _ECHO_RE.search(_SCRIPT_TAG.sub(" ", html))
    echo_total = int(m.group(2)) if m else None
    tree = LexborHTMLParser(_redact_html(html))
    items, seen, dupes, undated = [], set(), 0, 0
    for tr in tree.css("tr"):
        a = next((x for x in tr.css("a") if _DOC_HREF.search(x.attributes.get("href") or "")), None)
        if not a:
            continue
        url = urljoin(base_url, (a.attributes.get("href") or "").strip())
        pr = urlparse(url)
        if not pr.path.lower().endswith("/board/view.asp") or not re.fullmatch(r"\d{5,}", (parse_qs(pr.query).get("id") or [""])[0]):
            continue
        board = unit = pub = None
        att = False
        for td in tr.css("td"):
            txt = td.text(strip=True)
            if board is None and td.css_first("a[href*='infotype=']") and 0 < len(txt) <= 6:
                board = BOARD_CANON.get(txt, txt)
            elif unit is None and (lnk := td.css_first("a")) and (om := _UNIT_ONCLICK.search(lnk.attributes.get("onclick") or "")):
                unit = om.group(1).strip()
            elif pub is None and (dm := _DATE_CELL.match(txt)):
                pub = f"{int(dm.group(1)):04d}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
            elif not att and td.css_first("img[src*='attach']"):
                att = True
        if pub is None:
            undated += 1
            continue
        key = url.lower()
        if key in seen:
            dupes += 1
            continue
        seen.add(key)
        t_attr = (a.attributes.get("title") or "").strip()
        t_txt = a.text(strip=True)
        title = (t_attr if len(t_attr) > len(t_txt) else t_txt).rstrip("…").strip()
        items.append({"url": url, "title": title, "board": board or "未分类", "unit": unit or "", "date": pub, "att": att})
    if undated:
        raise SiteMismatch(f"有 {undated} 行公文缺少日期格，站方版式可能已改")
    accounted = len(items) + dupes
    if echo_total is not None and not (len(items) <= echo_total <= accounted):
        raise SiteMismatch(f"站方回显 {echo_total} 条，实际解析 {len(items)} 条（含重复 {accounted} 条）")
    if len(items) >= 999 or (echo_total is not None and echo_total >= 1000):
        raise SiteMismatch(f"命中站方 1000 条截断上限（解析 {len(items)} / 回显 {echo_total}）")
    return items, echo_total, accounted


def parse_article(html: str, base_url: str) -> dict:
    tree = LexborHTMLParser(_redact_html(html))
    for tag in ("script", "style", "noscript", "iframe", "form"):
        for n in tree.css(tag):
            n.remove()
    body = max(
        (el for sel in ("div", "td") for el in tree.css(sel) if len(el.text(strip=True)) > 120),
        key=lambda el: len(el.text(strip=True)) - len(el.css("a")) * 8,
        default=tree.css_first("body"),
    )
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\u00a0]+", " ", body.text(separator="\n"))).strip() if body else ""
    text = _VIEWER_TRACE.sub("", text).strip()
    atts = sorted({urljoin(base_url, a.attributes["href"].strip()) for a in (body.css("a") if body else [])
                   if a.attributes.get("href") and _ATT_EXT.search(a.attributes["href"].strip())})
    imgs, seen_i = [], set()
    for img in (body.css("img") if body else []):
        src = (img.attributes.get("src") or "").strip()
        if not src or src.lower().startswith("data:") or _CHROME_IMG.search(src):
            continue
        u = urljoin(base_url, src)
        p = urlparse(u).path.lower()
        if _IMG_EXT.search(p) and not (p.endswith(".gif") and "/images/" in p) and u not in seen_i:
            seen_i.add(u)
            imgs.append(u)
    return {"text": text, "attachments": atts, "images": imgs}


# ------------------------------------------------------------------ LLM
def _parse_json(text: str) -> dict:
    dec = json.JSONDecoder()
    first_list = None
    for cand in [m.group(1) for m in _FENCE.finditer(text or "")] + [text or ""]:
        i = 0
        while i < len(cand):
            if cand[i] not in "{[":
                i += 1
                continue
            try:
                val, end = dec.raw_decode(cand, i)
            except ValueError:
                i += 1
                continue
            i = end
            if isinstance(val, dict):
                return val
            if isinstance(val, list) and first_list is None:
                first_list = val
    if first_list is not None:
        return {"items": first_list}
    raise ValueError("模型输出里没有 JSON")


def _chat(cfg: Cfg, prompt: str, images: list[str] | None = None) -> dict:
    prompt = _VIEWER_TRACE.sub("", prompt)
    content: str | list[dict] = ([{"type": "text", "text": prompt}, *({"type": "image_url", "image_url": {"url": u}} for u in images)]
                                 if images else prompt)
    body: dict = {"model": cfg.llm_model, "messages": [{"role": "user", "content": content}]}
    if cfg.llm_effort:
        body["reasoning_effort"] = cfg.llm_effort
    resp = httpx.post(f"{cfg.llm_base}/chat/completions", headers={"Authorization": f"Bearer {cfg.llm_key}"}, json=body, timeout=180)
    if images and resp.status_code == 400:
        return _chat(cfg, prompt, None)
    resp.raise_for_status()
    msg = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not msg.strip():
        raise RuntimeError("模型返回空 content")
    return _parse_json(msg)


# ------------------------------------------------------------------ 邮件渲染与发送
def _inline(s: str) -> str:
    s = _BOLD_RE.sub(r"<strong>\1</strong>", html_mod.escape(s, quote=True))
    return _URL_RE.sub(r'<a href="\1" style="color:#1a56db;text-decoration:none;word-break:break-all;">\1</a>', s)


def _to_html(title: str, md: str) -> str:
    lines, out, in_ul, i = md.splitlines(), [], False, 0
    close = lambda: (out.append("</ul>"), False)[1] if in_ul else False
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            in_ul = close()
        elif s.startswith("### "):
            in_ul = close(); out.append(f'<h3 style="margin:16px 0 6px;padding-left:10px;border-left:3px solid #2563eb;font-size:15px;">{_inline(s[4:])}</h3>')
        elif s.startswith("## "):
            in_ul = close()
            st = "margin:16px 0 8px;padding:6px 10px;background:#fffbeb;border-left:3px solid #d97706;font-size:15px;color:#92400e;" if "近期截止" in s else "margin:20px 0 8px;padding-bottom:6px;border-bottom:1px solid #e5e7eb;font-size:17px;"
            out.append(f'<h2 style="{st}">{_inline(s[3:])}</h2>')
        elif s.startswith("# "):
            in_ul = close(); out.append(f'<h1 style="margin:0 0 12px;font-size:20px;">{_inline(s[2:])}</h1>')
        elif s.startswith("- "):
            if not in_ul:
                out.append('<ul style="margin:6px 0 12px;padding-left:20px;">'); in_ul = True
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if nxt.startswith(("http://", "https://")) and lines[i + 1].startswith("  "):
                out.append(f'<li style="margin:4px 0;"><a href="{html_mod.escape(nxt, quote=True)}" style="color:#1a56db;text-decoration:none;">{_BOLD_RE.sub(r"<strong>\1</strong>", html_mod.escape(s[2:].strip(), quote=True))}</a></li>')
                i += 2; continue
            out.append(f'<li style="margin:4px 0;">{_inline(s[2:].strip())}</li>')
        else:
            in_ul = close()
            st = "margin:16px 0 0;padding-top:8px;border-top:1px solid #f3f4f6;font-size:12px;color:#9ca3af;" if s.startswith("数据核对：") else "margin:6px 0;font-size:14px;line-height:1.65;"
            out.append(f'<p style="{st}">{_inline(s)}</p>')
        i += 1
    close()
    return ('<!doctype html><html><body style="margin:0;padding:16px;background:#f9fafb;font-family:-apple-system,PingFang SC,sans-serif;">'
            f'<div style="max-width:680px;margin:0 auto;padding:20px;background:#fff;border:1px solid #e5e7eb;border-radius:10px;color:#1f2937;">{"".join(out)}</div></body></html>')


def send_mail(cfg: Cfg, title: str, body: str) -> str:
    clean = lambda t: _NAME_ID_PAIR.sub("[已脱敏]", _VIEWER_TRACE.sub("", t))
    title, body = clean(title), clean(body)
    if not (cfg.smtp_host and cfg.smtp_to):
        print(f"=== {title} ===\n{body}")
        return "stdout"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, (cfg.smtp_from or cfg.smtp_user), cfg.smtp_to
    msg.set_content(body)
    msg.add_alternative(_to_html(title, body), subtype="html")
    ctx = ssl.create_default_context()
    cls = smtplib.SMTP_SSL if cfg.smtp_port == 465 else smtplib.SMTP
    kw = {"context": ctx} if cfg.smtp_port == 465 else {}
    with cls(cfg.smtp_host, cfg.smtp_port, timeout=45, **kw) as s:
        if cfg.smtp_port != 465:
            s.starttls(context=ctx)
        if cfg.smtp_user:
            s.login(cfg.smtp_user, cfg.smtp_pass)
        s.send_message(msg)
    return f"smtp:{cfg.smtp_to}"


# ------------------------------------------------------------------ 主流程
def run_daily(cfg: Cfg, day: str, *, deliver: bool = True) -> tuple[str, str]:
    if not cfg.cookie:
        raise SessionExpired("未设置 GWT_COOKIE")
    host = urlparse(cfg.listing_url).netloc.lower()
    with httpx.Client(headers={"User-Agent": UA, "Cookie": cfg.cookie, "Referer": BASE_URL}, timeout=25, follow_redirects=False) as client:
        _, _, raw_list, list_url = _get(client, cfg.listing_url, host)
        all_rows, echo_total, _ = parse_listing(raw_list.decode("utf-8"), list_url)
        items = [r for r in all_rows if r["date"] == day]
        selected, overview, arts, summaries, deadlines = [], "", [], {}, {}

        if items and cfg.llm_ok:
            prof = f"读者画像（优先照顾，无关尽量不选）：\n{cfg.user_profile}\n\n" if cfg.user_profile else ""
            triage_p = (f"你是高校公文助理。以下是 {day} 全部公文标题。\n{prof}"
                        f"1) 挑出真正与读者画像强相关、值得读正文的 url（宁缺勿滥，平时通常 0~5 条，重要通知扎堆时可多挑，最多不超过 {cfg.max_selected} 条，url逐字照抄）；\n"
                        f"2) 写≤300字全局概览 general_summary。只输出 JSON：{{\"selected_urls\":[],\"general_summary\":\"\"}}\n"
                        + json.dumps(items, ensure_ascii=False))
            try:
                t_obj = _chat(cfg, triage_p)
                allowed = {r["url"] for r in items}
                selected = list(dict.fromkeys(str(u).strip() for u in (t_obj.get("selected_urls") or []) if str(u).strip() in allowed))[: cfg.max_selected]
                overview = str(t_obj.get("general_summary") or "").strip()
            except Exception as e:
                overview = f"（筛选模型调用失败：{e}）"

            idx = {r["url"]: r for r in items}
            img_budget = 8
            for u in selected:
                try:
                    st, _, raw_art, art_url = _get(client, u, host, wait=cfg.min_interval + random.uniform(0, 1))
                except SessionExpired:
                    raise
                except Exception:
                    continue
                if st != 200:
                    continue
                art = parse_article(raw_art.decode("utf-8"), art_url)
                img_data = []
                for iu in art["images"][: min(3, img_budget)]:
                    if urlparse(iu).netloc.lower() != host:
                        continue
                    try:
                        ist, ic, iraw, _ = _get(client, iu, host, wait=0.5)
                        if ist == 200 and ic in {"image/jpeg", "image/png", "image/webp", "image/gif"} and 0 < len(iraw) <= 2_000_000:
                            img_data.append(f"data:{ic};base64,{base64.b64encode(iraw).decode('ascii')}")
                    except SessionExpired:
                        raise
                    except Exception:
                        continue
                img_budget -= len(img_data)
                if art["text"] or img_data:
                    arts.append({**idx[u], **art, "image_data": img_data})

            if arts:
                all_imgs = [x for a in arts for x in a["image_data"]]
                payload = [{"url": a["url"], "title": a["title"], "board": a["board"], "unit": a["unit"],
                            "text": a["text"][: cfg.max_body_chars], **({"image_count": len(a["image_data"])} if a["image_data"] else {})} for a in arts]
                deep_p = ("逐篇总结≤200字（干什么/给谁/时间/地点/电话逐位照抄，结合附带图片），并提取简短 deadline（无则空串）。"
                          '只输出 JSON：{"items":[{"url":"","summary":"","deadline":""}]}\n' + json.dumps(payload, ensure_ascii=False))
                try:
                    for row in (_chat(cfg, deep_p, all_imgs or None).get("items") or []):
                        if isinstance(row, dict) and row.get("url") in idx and row.get("summary"):
                            summaries[row["url"]] = str(row["summary"]).strip()
                            dl = str(row.get("deadline") or "").strip()
                            if dl and dl not in ("无", "正文未明确"):
                                deadlines[row["url"]] = dl
                except Exception:
                    pass

    dt = datetime.strptime(day, "%Y-%m-%d")
    suffix = f" · {len(items)}条／精选{len(arts)}篇" if (items and arts) else (f" · {len(items)}条" if items else "")
    title = f"公文通日报 {day}（{WEEK[dt.weekday()]}）{suffix}"
    lines = [f"# {title}", ""]
    if deadlines and arts:
        lines.append("## ⏰ 近期截止 / 重要时间")
        lines.extend(f"- **{deadlines[a['url']]}** — {a['title']}\n    {a['url']}" for a in arts if a["url"] in deadlines)
        lines.append("")
    if arts:
        lines.append(f"## 精选 {len(arts)} 条（已读正文）")
        for n, a in enumerate(arts, 1):
            lines += [f"\n### {n}. [{a['board']}｜{a['unit'] or '未标单位'}] {a['title']}",
                      summaries.get(a["url"]) or a["text"][:220] or "（见原文图片）", f"链接：{a['url']}"]
            if a["attachments"]:
                lines += ["附件："] + [f"  - {x}" for x in a["attachments"]]
    else:
        lines.append("## 精选：本轮无需读正文" if items else "## 精选：当天无公文")
    lines += ["", "## 当日概览", overview or f"共 {len(items)} 条公文。"]
    if items:
        lines += ["", f"## 全量清单（{len(items)} 条）"]
        fetched, groups = {a["url"] for a in arts}, {}
        for r in items:
            groups.setdefault(r["board"], []).append(r)
        for b, rs in groups.items():
            lines.append(f"\n**{b}**（{len(rs)}）")
            for r in rs:
                lines.append(f"- {'★' if r['url'] in fetched else ' '} {r['unit']}｜{r['title']}{' 📎' if r['att'] else ''}\n    {r['url']}")
    if echo_total is not None:
        lines += ["", f"数据核对：通过（列表共 {echo_total} 条，无遗漏）"]
    md = "\n".join(lines) + "\n"
    if deliver and not (cfg.quiet_if_empty and not items):
        send_mail(cfg, title, md)
    return title, md


def _save_cookie_to_env(env_file: Path, new_cookie: str) -> None:
    if "\n" in new_cookie or "\r" in new_cookie:
        raise ValueError("Cookie 含非法换行符")
    text = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    new_text, n = re.subn(r"^GWT_COOKIE=.*$", lambda _: f"GWT_COOKIE={new_cookie}", text, count=1, flags=re.M)
    if n == 0:
        sep = "" if (not text or text.endswith("\n")) else "\n"
        new_text = f"{text}{sep}GWT_COOKIE={new_cookie}\n"
    tmp = env_file.with_name(env_file.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_file)


def _parse_cas_cookie_jar(raw: str) -> httpx.Cookies:
    jar = httpx.Cookies()
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name or not value:
            continue
        path = "/authserver" if name.upper() == "CASTGC" else "/"
        jar.set(name, value, domain="authserver.szu.edu.cn", path=path)
    return jar


def _refresh_cookie_from_cas(cfg: Cfg) -> tuple[bool, str]:
    if not cfg.cas_cookie:
        return False, "未配置 GWT_CAS_COOKIE"
    if "castgc=" not in cfg.cas_cookie.lower():
        return False, "GWT_CAS_COOKIE 中缺少 CASTGC"
    jar = _parse_cas_cookie_jar(cfg.cas_cookie)
    base_host = urlparse(cfg.listing_url).netloc.lower()
    allowed_hosts = {base_host, "authserver.szu.edu.cn"}
    try:
        with httpx.Client(cookies=jar, headers={"User-Agent": UA}, timeout=25, follow_redirects=False) as c:
            cur = cfg.listing_url
            final_html = ""
            final_url = cur
            for _ in range(12):
                resp = c.get(cur)
                if 300 <= resp.status_code < 400 and (loc := resp.headers.get("location")):
                    nxt = urljoin(str(resp.url), loc)
                    nxt_host = urlparse(nxt).netloc.lower()
                    if nxt_host not in allowed_hosts:
                        return False, f"CAS 跳转到非预期域名：{nxt_host}"
                    cur = nxt
                    continue
                final_url = str(resp.url)
                final_html = resp.content.decode("gb18030", errors="replace")
                break
            else:
                return False, "CAS 重定向次数过多"

            low_url = final_url.lower()
            head = final_html[:8000]
            if "reauthloginview" in low_url or "reauthcheck" in low_url:
                return False, "统一身份认证要求重新验证（reAuth/多因子）"
            if "authserver" in low_url or _LOGIN_TITLE.search(head) or _PASSWORD_INPUT.search(head):
                return False, "GWT_CAS_COOKIE 已失效或需要重新登录"
            if base_host not in low_url or "view.asp?id=" not in final_html:
                return False, f"CAS 跳转后未进入公文通列表页（{final_url}）"

            asp = [
                f"{ck.name}={ck.value}"
                for ck in c.cookies.jar
                if "szu.edu.cn" in (ck.domain or "").lower()
                and ck.name.upper().startswith("ASPSESSIONID")
                and ck.value
            ]
            names = [
                ck.name
                for ck in c.cookies.jar
                if "szu.edu.cn" in (ck.domain or "").lower()
                and ck.name.upper().startswith("ASPSESSIONID")
                and ck.value
            ]
    except Exception as exc:
        return False, f"CAS 换票请求失败：{exc}"

    if not asp:
        return False, "CAS 跳转成功但未获得 ASPSESSIONID Cookie"
    new_cookie = "; ".join(asp)
    try:
        with httpx.Client(headers={"User-Agent": UA, "Cookie": new_cookie}, timeout=25, follow_redirects=False) as c:
            _get(c, cfg.listing_url, base_host)
    except Exception as exc:
        return False, f"新换取的 ASPSESSIONID 校验未通过：{exc}"
    _save_cookie_to_env(cfg.env_file, new_cookie)
    cfg.cookie = new_cookie
    return True, f"已通过 GWT_CAS_COOKIE 自动续期（{', '.join(names)}）"


def run_keepalive(cfg: Cfg, *, alert_once: bool = False) -> int:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    marker = cfg.state_dir / "locks" / "keepalive-dead.lock"
    fp = hashlib.sha256(f"{cfg.cookie}|{cfg.cas_cookie}".encode("utf-8")).hexdigest()[:16]
    if alert_once and marker.exists() and marker.read_text(encoding="utf-8").strip() == fp:
        return 0
    host = urlparse(cfg.listing_url).netloc.lower()
    try:
        with httpx.Client(headers={"User-Agent": UA, "Cookie": cfg.cookie}, timeout=25, follow_redirects=False) as c:
            _get(c, cfg.listing_url, host)
        if marker.exists():
            marker.unlink()
        print(f"[{ts}] keepalive OK")
    except SessionExpired as exc:
        cas_note = ""
        if cfg.cas_cookie:
            ok, msg = _refresh_cookie_from_cas(cfg)
            if ok:
                marker.unlink(missing_ok=True)
                print(f"[{ts}] keepalive OK ({msg})")
                return 0
            cas_note = f"\n\n已尝试用 GWT_CAS_COOKIE 自动换票，未成功：{msg}"
        if alert_once:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(fp + "\n", encoding="utf-8")
            tip = "请双击「同步深大登录态.command」并粘贴浏览器中新的 CASTGC，同步后自动恢复。"
            send_mail(cfg, "⚠️ 公文通保温已暂停：会话失效", f"{exc}{cas_note}\n\n{tip}")
        print(f"[{ts}] keepalive expired: {exc}" + (f" | cas: {cas_note.strip()}" if cas_note else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gongwentong")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily"); d.add_argument("--date"); d.add_argument("--no-deliver", action="store_true")
    k = sub.add_parser("keepalive"); k.add_argument("--alert-once", action="store_true")
    c = sub.add_parser("check"); c.add_argument("--test-delivery", action="store_true")
    ns = p.parse_args(argv)
    cfg = Cfg.from_env()
    if ns.cmd == "check":
        has_cas = "castgc=" in cfg.cas_cookie.lower()
        print(f"cookie={'OK' if 'aspsessionid' in cfg.cookie.lower() else 'MISSING/WARN'} cas={'OK' if has_cas else 'OFF'} llm={cfg.llm_ok} smtp={cfg.smtp_to or 'stdout'}")
        if ns.test_delivery:
            print("sent ->", send_mail(cfg, "公文通 · 投递自检", "这是一条自检邮件。"))
        return 0
    if ns.cmd == "keepalive":
        return run_keepalive(cfg, alert_once=ns.alert_once)
    day = ns.date or (datetime.now().date() - timedelta(days=1)).isoformat()
    try:
        try:
            title, md = run_daily(cfg, day, deliver=not ns.no_deliver)
        except SessionExpired as exc:
            if not cfg.cas_cookie:
                raise
            ok, msg = _refresh_cookie_from_cas(cfg)
            if not ok:
                raise SessionExpired(f"{exc}\n\n已尝试用 GWT_CAS_COOKIE 自动换票，未成功：{msg}\n\n请双击「同步深大登录态.command」并粘贴浏览器中新的 CASTGC。") from exc
            (cfg.state_dir / "locks" / "keepalive-dead.lock").unlink(missing_ok=True)
            title, md = run_daily(cfg, day, deliver=not ns.no_deliver)
        print(f"[{day}] {title}")
        if ns.no_deliver:
            print(md)
        return 0
    except (SessionExpired, SiteMismatch, Exception) as exc:
        if not ns.no_deliver:
            send_mail(cfg, f"⚠️ 公文通日报异常：{type(exc).__name__}", str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4 if isinstance(exc, SiteMismatch) else 1


if __name__ == "__main__":
    raise SystemExit(main())
