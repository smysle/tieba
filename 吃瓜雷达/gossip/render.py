#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告渲染：Markdown → HTML，以及能直接截图发帖的独立报告页。"""
from __future__ import annotations

import base64
import html
import re
import time
import urllib.parse
from typing import List, Optional

from . import util

_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UNSAFE_URL_CHARS_RE = re.compile(r'["\'<>\s\x00-\x1f\x7f]')
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"(!?)\[([^\[\]\n]+)\]\(([^\s()\n]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_TABLE_CELL_SEP_RE = re.compile(r"^:?-{1,}:?$")

_MAX_QUOTE_DEPTH = 8
_ALLOWED_COVER_PREFIXES = ("data:image/", "/covers/", "http://", "https://")


# ------------------------------------------------------------------ Markdown
def _is_safe_http_url(url: str) -> bool:
    if not url or _UNSAFE_URL_CHARS_RE.search(url):
        return False
    low = url.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return bool(parsed.hostname)


def _apply_emphasis(text: str) -> str:
    text = _BOLD_RE.sub(r"<strong>\1</strong>", text)
    text = _ITALIC_STAR_RE.sub(r"<em>\1</em>", text)
    text = _ITALIC_UNDER_RE.sub(r"<em>\1</em>", text)
    return text


def _inline(text: str) -> str:
    raw = str(text or "").replace("\x00", "")
    placeholders: List[str] = []

    def stash(fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(fragment)
        return "\x00P%d\x00" % idx

    def _code_sub(match: re.Match) -> str:
        return stash("<code>%s</code>" % html.escape(match.group(1), quote=True))

    raw = _CODE_SPAN_RE.sub(_code_sub, raw)

    def _link_sub(match: re.Match) -> str:
        is_img = bool(match.group(1))
        label = match.group(2)
        url = match.group(3)
        if not _is_safe_http_url(url):
            return match.group(0)
        safe_url = html.escape(url, quote=True)
        safe_label = _apply_emphasis(html.escape(label, quote=True))
        if is_img and not safe_label.startswith("["):
            safe_label = "[图] " + safe_label
        return stash(
            '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>'
            % (safe_url, safe_label)
        )

    raw = _LINK_RE.sub(_link_sub, raw)
    escaped = html.escape(raw, quote=True)
    formatted = _apply_emphasis(escaped)

    for idx in range(len(placeholders) - 1, -1, -1):
        formatted = formatted.replace("\x00P%d\x00" % idx, placeholders[idx])
    return formatted


def _is_table_sep(line: str) -> bool:
    s = (line or "").strip()
    if not s or "-" not in s or "|" not in s:
        return False
    inner = s.strip("|")
    if not inner:
        return False
    cells = inner.split("|")
    return bool(cells) and all(_TABLE_CELL_SEP_RE.match(c.strip()) for c in cells)


def markdown_to_html(md: str, _depth: int = 0) -> str:
    lines = (md or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []
    i = 0
    in_list = False
    list_tag = "ul"

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</%s>" % list_tag)
            in_list = False

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            close_list()
            i += 1
            continue

        if stripped.startswith("```"):
            close_list()
            i += 1
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            out.append("<pre><code>%s</code></pre>" % html.escape("\n".join(code), quote=True))
            i += 1
            continue

        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            close_list()
            level = len(heading.group(1))
            out.append("<h%d>%s</h%d>" % (level, _inline(heading.group(2)), level))
            i += 1
            continue

        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", stripped):
            close_list()
            out.append("<hr>")
            i += 1
            continue

        if stripped.startswith("|") and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
            close_list()
            header = [c for c in stripped.strip("|").split("|")]
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c for c in lines[i].strip().strip("|").split("|")])
                i += 1
            out.append("<table><thead><tr>%s</tr></thead><tbody>" % "".join(
                "<th>%s</th>" % _inline(c.strip()) for c in header))
            for row in rows:
                out.append("<tr>%s</tr>" % "".join(
                    "<td>%s</td>" % _inline(c.strip()) for c in row))
            out.append("</tbody></table>")
            continue

        if stripped.startswith(">"):
            close_list()
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            if _depth >= _MAX_QUOTE_DEPTH:
                inner_lines = [_inline(q.lstrip("> ").strip() or q) for q in quote if q.strip()]
                inner = "<p>%s</p>" % "<br>".join(inner_lines) if inner_lines else ""
            else:
                inner = markdown_to_html("\n".join(quote), _depth=_depth + 1)
            out.append("<blockquote>%s</blockquote>" % inner)
            continue

        ordered = re.match(r"^\s*(\d+)[.、)]\s+(.*)$", line)
        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        if ordered or bullet:
            tag = "ol" if ordered else "ul"
            if not in_list or list_tag != tag:
                close_list()
                list_tag = tag
                out.append("<%s>" % tag)
                in_list = True
            content = ordered.group(2) if ordered else bullet.group(1)
            out.append("<li>%s</li>" % _inline(content))
            i += 1
            continue

        close_list()
        para = [stripped]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if (not nxt or nxt.startswith(("#", ">", "|", "```"))
                    or re.match(r"^(-{3,}|\*{3,}|_{3,})$", nxt)
                    or re.match(r"^\s*(\d+)[.、)]\s+", lines[i])
                    or re.match(r"^\s*[-*+]\s+", lines[i])):
                break
            para.append(nxt)
            i += 1
        out.append("<p>%s</p>" % "<br>".join(_inline(p) for p in para))
    close_list()
    return "\n".join(out)


# ------------------------------------------------------------------ 封面图
def _clean_svg_text(text: str) -> str:
    return _XML_CTRL_RE.sub("", str(text or ""))


def _safe_cover_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or _UNSAFE_URL_CHARS_RE.search(s):
        return ""
    low = s.lower()
    if not any(low.startswith(prefix) for prefix in _ALLOWED_COVER_PREFIXES):
        return ""
    return s


def _cover_lines(title: str) -> List[str]:
    """给右侧插图留出空间，长标题优先在中间附近的分隔处换行。"""
    title = util.one_line(_clean_svg_text(title), 34)
    if len(title) <= 17:
        return [title]
    middle = (len(title) + 1) // 2
    breaks = [m.end() for m in re.finditer(r"[\s，、。！？：·｜|,!?]+", title)
              if len(title) - 17 <= m.end() <= 17 and abs(m.end() - middle) <= 3]
    split = min(breaks, key=lambda i: abs(i - middle), default=middle)
    return [title[:split].rstrip(" ·｜|"), title[split:].lstrip(" ·｜|")]


def cover_svg(title: str, subtitle: str, date_text: str, seed: int = 0,
              *, mode_name: str = "吃瓜日报") -> str:
    palettes = [
        ("#fdfaf8", "#f8e6ed", "#bd416e"),
        ("#fdfaf8", "#f6eee2", "#c98a2e"),
        ("#fbf7f8", "#f4e9e4", "#d66558"),
        ("#fbf7f8", "#f1e8ef", "#8f5c6e"),
    ]
    bg, bg2, accent = palettes[abs(seed) % len(palettes)]
    mode_name = html.escape(util.one_line(_clean_svg_text(mode_name), 12), quote=True)
    lines = _cover_lines(title)
    title_rows = "".join(
        '<tspan x="0" y="%d">%s</tspan>' % (312 - 56 * (len(lines) - index - 1), html.escape(line))
        for index, line in enumerate(lines)
    )
    subtitle = html.escape(util.one_line(_clean_svg_text(subtitle), 32), quote=True)
    date_text = html.escape(util.clip(_clean_svg_text(date_text), 32), quote=True)
    grid = "\n  ".join(
        '<line x1="%d" y1="0" x2="%d" y2="630"/>' % (x, x + 170)
        for x in range(-100, 1300, 170))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">
<defs>
  <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0%" stop-color="{bg}"/><stop offset="100%" stop-color="{bg2}"/>
  </linearGradient>
  <radialGradient id="glow" cx="0.82" cy="0.16" r="0.66">
    <stop offset="0%" stop-color="{accent}" stop-opacity="0.20"/>
    <stop offset="100%" stop-color="{accent}" stop-opacity="0"/>
  </radialGradient>
</defs>
<rect width="1200" height="630" fill="url(#bg)"/>
<rect width="1200" height="630" fill="url(#glow)"/>
<g opacity="0.07" stroke="{accent}" stroke-width="1">
  {grid}
</g>
<g transform="translate(88,96)">
  <text x="0" y="0" font-family="PingFang SC, Noto Sans SC, sans-serif" font-size="24"
        fill="{accent}" letter-spacing="5">瓜田雷达</text>
  <text x="0" y="94" font-family="Songti SC, Noto Serif SC, serif" font-size="62"
        font-weight="500" fill="#211419">{mode_name}</text>
  <text x="0" y="148" font-family="PingFang SC, Noto Sans SC, sans-serif" font-size="21"
        fill="#6b515b">{date_text}</text>
  <text font-family="Songti SC, Noto Serif SC, serif" font-size="43"
        font-weight="500" fill="#211419">{title_rows}</text>
  <text x="0" y="372" font-family="PingFang SC, Noto Sans SC, sans-serif" font-size="23"
        fill="#59424b">{subtitle}</text>
  <text x="0" y="458" font-family="PingFang SC, Noto Sans SC, sans-serif" font-size="18"
        fill="{accent}">贴吧 · 楼层实况 · 自动切瓜</text>
</g>
<g transform="translate(978,392)">
  <circle r="118" fill="{accent}" fill-opacity="0.07"/>
  <path d="M-96,30 A96,96 0 0 0 96,30 Z" fill="#2f986f"/>
  <path d="M-84,30 A84,84 0 0 0 84,30 Z" fill="#e0567f"/>
  <path d="M-84,30 A84,84 0 0 0 84,30" fill="none" stroke="#fdfaf8" stroke-opacity="0.7" stroke-width="3"/>
  <ellipse cx="-36" cy="52" rx="5" ry="7.5" fill="#5c2a3a" opacity="0.55"/>
  <ellipse cx="0" cy="66" rx="5" ry="7.5" fill="#5c2a3a" opacity="0.55"/>
  <ellipse cx="36" cy="52" rx="5" ry="7.5" fill="#5c2a3a" opacity="0.55"/>
</g>
</svg>"""


def cover_data_uri(svg: str) -> str:
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return "data:image/svg+xml;base64," + encoded


# ------------------------------------------------------------------ 报告页
REPORT_CSS = """
:root,.export-sheet{
  --ink:#211419;--sub:#59424b;--line:rgba(96,62,74,.12);--accent:#bd416e;
  --paper:#ffffff;--canvas:#fdfaf8;--soft:#f9f2f5;--berry-soft:#fff0f5;
  --serif:"Songti SC","SimSun","STSong","Noto Serif CJK SC","Noto Serif SC","Cormorant Garamond",serif;
  --sans:-apple-system,BlinkMacSystemFont,"SF Pro Display","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
}
*{box-sizing:border-box}
body,.export-sheet{margin:0;background:var(--canvas);color:var(--ink);font-family:var(--sans);
 line-height:1.78;-webkit-font-smoothing:antialiased}
.wrap{max-width:900px;margin:0 auto;padding:28px 18px 60px}
.paper{background:var(--paper);border-radius:24px;overflow:hidden;overflow-wrap:anywhere;
 box-shadow:0 24px 60px -22px rgba(58,36,46,.18),0 6px 16px rgba(58,36,46,.05);
 border:1px solid var(--line)}
.cover{display:block;width:100%;height:auto}
.masthead{display:flex;justify-content:space-between;align-items:baseline;
 padding:22px 44px 0;color:var(--sub);font-size:12px;letter-spacing:.6px}
.masthead b{color:var(--accent);letter-spacing:2.4px;font-size:12px;font-weight:600}
.body{padding:10px 44px 44px}
h1{font-family:var(--serif);font-weight:500;font-size:32px;line-height:1.35;margin:14px 0 6px;
 letter-spacing:-.3px;color:var(--ink)}
h2{font-family:var(--sans);font-size:20px;margin:36px 0 10px;padding-left:12px;
 border-left:4px solid var(--accent);line-height:1.4;color:var(--ink)}
h3{font-size:16.5px;margin:22px 0 8px;color:var(--ink)}
p{margin:10px 0;font-size:15.5px;color:var(--ink)}
ul,ol{margin:10px 0;padding-left:24px}
li{margin:6px 0;font-size:15px;color:var(--ink)}
blockquote{margin:14px 0;padding:12px 18px;background:#fbf7f8;
 border-left:3px solid rgba(189,65,110,.35);border-radius:0 10px 10px 0;
 color:var(--sub);font-size:14.8px}
blockquote blockquote{background:transparent;border-left:2px solid var(--line);margin:8px 0}
table{width:100%;border-collapse:collapse;margin:16px 0;font-size:13.8px}
th,td{border:1px solid var(--line);padding:9px 11px;text-align:left;vertical-align:top}
td:first-child,th:first-child{min-width:4em}
td[data-label="出处"]{min-width:9em}
th{background:var(--soft);font-weight:600;color:var(--ink)}
tr:nth-child(even) td{background:#fdfaf8}
code{background:var(--soft);border:1px solid var(--line);padding:1px 5px;border-radius:5px;
 font-size:12.5px;font-family:"SF Mono",Menlo,monospace}
pre{background:var(--soft);border:1px solid var(--line);border-radius:10px;white-space:pre-wrap;
 padding:12px 14px;margin:14px 0;font-size:12.5px;line-height:1.6}
pre code{background:transparent;border:0;padding:0;border-radius:0;font-size:inherit}
hr{border:0;border-top:1px dashed var(--line);margin:30px 0}
a{color:#a5335e}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 4px}
.chip{font-size:12px;color:var(--sub);background:var(--soft);border:1px solid var(--line);
 border-radius:999px;padding:4px 11px}
.foot{margin-top:30px;padding-top:16px;border-top:1px solid var(--line);
 font-size:12.2px;color:var(--sub);display:flex;justify-content:space-between;gap:12px}
.tools{position:fixed;right:22px;bottom:22px;display:flex;flex-direction:column;gap:8px;z-index:9}
.tools button{border:0;border-radius:999px;padding:10px 18px;background:#211419;color:#fbf6f3;
 font-size:12.5px;cursor:pointer;box-shadow:0 14px 30px -10px rgba(58,36,46,.4);
 font-family:var(--sans)}
.tools button.ghost{background:#ffffff;color:#211419;border:1px solid var(--line);
 box-shadow:0 6px 16px rgba(58,36,46,.08)}
.tools button:disabled{cursor:wait;opacity:.65}
@media screen and (max-width:640px){
 body,.export-sheet{line-height:1.7}
 .tools{left:10px;right:10px;bottom:10px;flex-direction:row;justify-content:center;gap:6px}
 .tools button{padding:8px 13px;font-size:11.5px}
 table{font-size:12.8px}
 .wrap{padding:14px 10px calc(70px + env(safe-area-inset-bottom))}
 .paper{border-radius:18px}
 .body{padding:6px 18px 26px}
 .masthead{padding:16px 18px 0}
 h1{font-size:24px}
 h2{font-size:18px;margin-top:28px}
 table.labeled,table.labeled tbody,table.labeled tr{display:block}
 table.labeled thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
 table.labeled tr{border:1px solid var(--line);border-radius:10px;padding:8px 10px;margin:10px 0}
 table.labeled td{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,3fr);gap:10px;
  border:0;padding:4px 0;white-space:normal;min-width:0;background:transparent}
 table.labeled td::before{content:attr(data-label);color:var(--sub);font-weight:600}
 table.labeled tr:nth-child(even){background:var(--soft)}
 .foot{flex-direction:column;gap:6px}
}
@media screen and (max-width:360px){
 .tools{gap:4px;left:4px;right:4px}
 .tools button{padding:8px;font-size:11px}
}
@media print{
 body{background:#fff}.tools{display:none}.paper{box-shadow:none;border:0;border-radius:0}
 .wrap{max-width:none;padding:0}.body{padding:0 6mm}
 tr,blockquote,h1,h2,h3{break-inside:avoid}
}
"""

REPORT_JS = """
function labelTables() {
  for (const table of document.querySelectorAll('.paper table')) {
    const headings = table.tHead?.rows[0]?.cells;
    if (!headings) { continue; }
    for (const cell of table.querySelectorAll('tbody td')) {
      cell.dataset.label = headings[cell.cellIndex]?.textContent || '';
      const value = document.createElement('div');
      value.append(...cell.childNodes);
      cell.appendChild(value);
    }
    table.classList.add('labeled');
  }
}

function exportStyles() {
  // 独立 SVG 的视口宽度与原页面不同，导出时固定当前生效的媒体规则。
  const styles = [];
  for (const sheet of document.styleSheets) {
    for (const rule of sheet.cssRules) {
      if (rule.type !== CSSRule.MEDIA_RULE) {
        styles.push(rule.cssText);
      } else if (matchMedia(rule.conditionText).matches) {
        for (const active of rule.cssRules) { styles.push(active.cssText); }
      }
    }
  }
  return styles.join('\\n');
}

async function saveLongImage() {
  const button = document.getElementById('btn-save-img');
  if (button.disabled) { return; }
  button.disabled = true;
  button.textContent = '生成中…';
  try {
    const paper = document.querySelector('.paper');
    await document.fonts.ready;
    await Promise.all(Array.from(paper.querySelectorAll('img'), image => image.decode()));
    const width = paper.offsetWidth;
    const height = paper.offsetHeight;
    const holder = document.createElement('div');
    holder.className = 'export-sheet';
    holder.style.width = width + 'px';
    const style = document.createElement('style');
    style.textContent = exportStyles();
    holder.append(style, paper.cloneNode(true));
    const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height + '">'
      + '<foreignObject width="100%" height="100%">'
      + new XMLSerializer().serializeToString(holder) + '</foreignObject></svg>';
    const image = new Image();
    image.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
    await image.decode();
    const scale = Math.min(2, 14000 / height, Math.sqrt(16000000 / (width * height)));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    const context = canvas.getContext('2d');
    context.fillStyle = '#fdfaf8';
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    if (!blob) { throw new Error('无法生成图片'); }
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = 'guatan-report.png';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 4000);
  } catch {
    alert('长图导出失败，可以使用打印功能另存为 PDF。');
  } finally {
    button.disabled = false;
    button.textContent = '保存长图';
  }
}
function copyMarkdown(){
  var el=document.getElementById('raw-md');
  var text=el?el.value:'';
  if(window.parent&&window.parent!==window){
    var targetOrigin=(window.location&&window.location.origin&&window.location.origin!=='null')?window.location.origin:'*';
    window.parent.postMessage({type:'guatan-copy-md',text:text},targetOrigin);
    return;
  }
  function fallback(){
    try{
      var ta=document.createElement('textarea');
      ta.value=text;
      ta.setAttribute('readonly','');
      ta.style.position='fixed';
      ta.style.left='-9999px';
      ta.style.top='0';
      document.body.appendChild(ta);
      ta.select();
      var ok=document.execCommand&&document.execCommand('copy');
      document.body.removeChild(ta);
      if(ok){alert('Markdown 已复制');return;}
    }catch(e){}
    alert('复制失败，请手动选择文本框内容');
  }
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(function(){alert('Markdown 已复制')},fallback);
  }else{
    fallback();
  }
}
(function(){
  labelTables();
  var btnImg=document.getElementById('btn-save-img');
  var btnCopy=document.getElementById('btn-copy-md');
  var btnPrint=document.getElementById('btn-print');
  if(btnImg)btnImg.addEventListener('click',saveLongImage);
  if(btnCopy)btnCopy.addEventListener('click',copyMarkdown);
  if(btnPrint)btnPrint.addEventListener('click',function(){window.print()});
})();
"""


def report_page(report: dict, thread: Optional[dict] = None,
                cover_url: str = "", nonce: str = "") -> str:
    meta = report.get("meta") or {}
    md = report.get("markdown") or ""
    body_md = re.sub(r"^\s*#\s+[^\n]*\n+", "", md, count=1) if md.lstrip().startswith("#") else md
    body = markdown_to_html(body_md)
    title = report.get("title") or "吃瓜报告"
    display_title = meta.get("thread_title") or title
    thread = thread or {}
    created_at = report.get("created_at") or time.time()
    cover_date = util.fmt_ts(created_at, "%Y.%m.%d") or util.fmt_ts(time.time(), "%Y.%m.%d")
    masthead_date = (util.fmt_ts(created_at, "%Y.%m.%d %H:%M")
                     or util.fmt_ts(time.time(), "%Y.%m.%d %H:%M"))

    mode_name = meta.get("mode_name") or ("吃瓜日报" if report.get("mode") == "daily" else "吃瓜报告")
    cover = _safe_cover_url(cover_url)
    if not cover:
        svg = cover_svg(meta.get("thread_title") or title,
                        "%s · %d 楼 / %d 人" % (
                            meta.get("forum") or "贴吧",
                            meta.get("floors") or 0, meta.get("participants") or 0),
                        cover_date,
                        util.stable_hash(str(report.get("id")), 4),
                        mode_name=mode_name)
        cover = cover_data_uri(svg)

    scope = report.get("scope") or "thread"
    chips = [
        ("%d 贴" % (meta.get("threads") or 0)) if scope == "story"
        else ("tid %s" % report.get("tid")),
        "%d 楼" % (meta.get("floors") or 0),
        "%d 人" % (meta.get("participants") or 0),
        "跨度 %s" % (util.human_span(meta.get("span") or 0) or "未知"),
        meta.get("mode_name") or report.get("mode") or "",
        meta.get("engine") or "",
    ]
    chip_html = "".join('<span class="chip">%s</span>' % html.escape(str(c), quote=True) for c in chips if c)

    source_tid = util.safe_int(report.get("tid") or meta.get("first_tid"), 0)
    if source_tid > 0:
        src_url = "https://tieba.baidu.com/p/%d" % source_tid
        safe_src = html.escape(src_url, quote=True)
        src_html = '来源：<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (safe_src, safe_src)
    else:
        src_html = "来源：贴吧"

    clean_nonce = str(nonce or "").strip()
    nonce_attr = (' nonce="%s"' % html.escape(clean_nonce, quote=True)) if clean_nonce else ""

    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s</title>
<style>%(css)s</style></head>
<body>
<div class="wrap"><div class="paper">
<img class="cover" src="%(cover)s" alt="%(mode_name)s封面">
<div class="masthead"><b>瓜田雷达</b><span>%(date)s</span></div>
<div class="body">
<h1>%(display_title)s</h1>
<div class="meta">%(chips)s</div>
%(body)s
<div class="foot">
  <span>%(src_html)s</span>
  <span>自动整理 · 仅供吃瓜参考 · 不构成事实认定</span>
</div>
</div></div></div>
<div class="tools">
  <button id="btn-save-img" type="button">保存长图</button>
  <button id="btn-copy-md" class="ghost" type="button">复制 Markdown</button>
  <button id="btn-print" class="ghost" type="button">打印 / PDF</button>
</div>
<textarea id="raw-md" style="position:fixed;left:-9999px;top:0">%(raw)s</textarea>
<script%(nonce_attr)s>%(js)s</script>
</body></html>""" % {
        "title": html.escape(title, quote=True),
        "display_title": html.escape(display_title, quote=True),
        "css": REPORT_CSS,
        "cover": html.escape(cover, quote=True),
        "date": html.escape(masthead_date, quote=True),
        "mode_name": html.escape(str(mode_name), quote=True),
        "chips": chip_html,
        "body": body,
        "src_html": src_html,
        "raw": html.escape(md, quote=True),
        "nonce_attr": nonce_attr,
        "js": REPORT_JS,
    }
