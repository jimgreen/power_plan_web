#!/usr/bin/env python3
"""软件说明书离线单文件 HTML 打包与原生 PDF 导出构建工具。

支持两种调用方式：
1. 被 server.py 动态导入调用：build_offline_html(WEB_ROOT) / build_pdf_bytes(WEB_ROOT)
2. 命令行直接预构建：python scripts/build_manual_exports.py
"""

from __future__ import annotations

import argparse
import base64
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import config

_EXPORT_LOCK = threading.Lock()

OFFLINE_CSS = """
:root {
  --bg: #cbd5e1;
  --surface: #ffffff;
  --subtle: #f1f5f9;
  --ink: #0f172a;
  --muted: #475569;
  --border: #cbd5e1;
  --border-soft: #e2e8f0;
  --accent: #0284c7;
  --accent-soft: #e0f2fe;
  --ok: #059669;
  --warn: #d97706;
  --mono: "JetBrains Mono", Consolas, "Courier New", monospace;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: "Microsoft YaHei", "PingFang SC", "Inter", system-ui, -apple-system, sans-serif;
  font-size: 13.5px;
  line-height: 1.68;
}
.offline-layout {
  display: grid;
  grid-template-columns: 270px minmax(0, 1fr);
  min-height: 100vh;
}
.offline-toc {
  position: sticky;
  top: 0;
  height: 100vh;
  overflow-y: auto;
  padding: 14px 12px;
  background: var(--surface);
  border-right: 1px solid var(--border);
}
.offline-toc-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-soft);
}
.offline-toc-top h2 {
  margin: 0;
  font-size: 14px;
  color: var(--ink);
}
.offline-print-btn {
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--accent);
  background: var(--accent);
  color: #ffffff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.offline-print-btn:hover { opacity: 0.92; }
.offline-toc input {
  width: 100%;
  height: 30px;
  padding: 0 10px;
  margin-bottom: 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 12px;
}
.offline-toc a {
  display: block;
  padding: 4px 8px;
  border-radius: 5px;
  text-decoration: none;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.4;
}
.offline-toc a.is-h2 { font-weight: 700; color: var(--ink); margin-top: 4px; }
.offline-toc a.is-h3 { padding-left: 18px; font-size: 12px; }
.offline-toc a:hover { background: var(--accent-soft); color: var(--accent); }
.offline-stage {
  padding: 20px 24px 48px;
}
/* 标准 A4 纸张（210mm × 297mm）居中呈现 */
.offline-main {
  width: 210mm;
  max-width: 100%;
  min-height: 297mm;
  margin: 0 auto;
  padding: 16mm 16mm 20mm;
  background: var(--surface);
  border: 1px solid #94a3b8;
  border-radius: 4px;
  box-shadow: 0 12px 32px rgba(15, 23, 42, 0.18);
}
.manual-hero {
  padding: 22px 24px;
  border-radius: 8px;
  background: linear-gradient(155deg, #e0f2fe 0%, #ffffff 55%, #f8fafc 100%);
  border: 1px solid var(--border);
  border-top: 4px solid var(--accent);
  margin-bottom: 22px;
}
.manual-hero-eyebrow {
  font-family: var(--mono);
  font-size: 11px;
  font-weight: 700;
  color: var(--accent);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  margin-bottom: 6px;
}
.manual-hero h1 { margin: 0 0 8px; font-size: 23px; color: var(--ink); line-height: 1.3; }
.manual-hero-lead { margin: 0 0 12px; color: var(--muted); }
.manual-hero-pills { display: flex; flex-wrap: wrap; gap: 6px; }
.manual-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 999px;
  background: #ffffff;
  border: 1px solid var(--border);
  font-size: 11.5px;
  color: var(--muted);
}
.manual-pill strong { color: var(--accent); font-family: var(--mono); }
.manual-cover-meta {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px dashed var(--border);
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 14px;
  font-size: 12px;
}
.manual-cover-meta div strong { display: block; font-size: 11px; color: var(--muted); font-weight: 600; margin-bottom: 2px; }
.manual-cover-meta div span { color: var(--ink); font-weight: 600; }
.manual-section { margin-top: 24px; padding-top: 16px; border-top: 1px solid var(--border-soft); }
.manual-section:first-of-type { margin-top: 0; padding-top: 0; border-top: 0; }
h2 {
  margin: 0 0 10px;
  font-size: 17px;
  color: var(--ink);
  display: flex;
  align-items: center;
  gap: 8px;
  break-after: avoid;
  page-break-after: avoid;
}
.manual-chapter-num {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  height: 22px;
  padding: 0 6px;
  border-radius: 5px;
  background: var(--accent-soft);
  border: 1px solid #bae6fd;
  color: var(--accent);
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 700;
}
h3 {
  margin: 16px 0 7px;
  font-size: 14.5px;
  padding-left: 9px;
  border-left: 3px solid var(--accent);
  color: var(--ink);
  break-after: avoid;
  page-break-after: avoid;
}
h4 { margin: 12px 0 6px; font-size: 13px; color: var(--ink); break-after: avoid; }
p { margin: 0 0 9px; color: #1e293b; }
ul, ol { margin: 0 0 10px; padding-left: 20px; color: #1e293b; }
li { margin-bottom: 4px; }
code {
  font-family: var(--mono);
  font-size: 11.5px;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--subtle);
  border: 1px solid var(--border-soft);
  color: #0369a1;
}
pre {
  margin: 8px 0 12px;
  padding: 9px 11px;
  border-radius: 6px;
  background: #f1f5f9;
  border: 1px solid var(--border);
  font-family: var(--mono);
  font-size: 11.5px;
  overflow-x: auto;
}
pre code { border: 0; background: transparent; padding: 0; color: var(--ink); }
.manual-table-wrap {
  margin: 10px 0 14px;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  break-inside: avoid;
}
table { width: 100%; border-collapse: collapse; font-size: 12px; background: var(--surface); }
thead { display: table-header-group; }
tr { break-inside: avoid; page-break-inside: avoid; }
th, td { padding: 6px 9px; text-align: left; vertical-align: middle; border-bottom: 1px solid var(--border-soft); }
thead th { background: var(--subtle); font-weight: 700; color: var(--ink); }
tbody tr:last-child td { border-bottom: 0; }
.manual-figure {
  width: 100%;
  max-width: 100%;
  min-width: 0;
  box-sizing: border-box;
  margin: 12px 0 16px;
  padding: 8px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface);
  overflow: hidden;
  break-inside: avoid;
  page-break-inside: avoid;
}
.manual-figure-frame {
  width: 100%;
  max-width: 100%;
  min-width: 0;
  box-sizing: border-box;
  border-radius: 5px;
  overflow: hidden;
  border: 1px solid var(--border-soft);
}
.manual-figure img {
  display: block;
  width: 100%;
  max-width: 100%;
  height: auto;
  object-fit: contain;
}
.manual-fig-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  width: 100%;
  max-width: 100%;
  margin: 10px 0 14px;
}
.manual-fig-grid .manual-figure { margin: 0; }
.manual-figure-zoom { display: none !important; }
.manual-figure figcaption { margin-top: 6px; font-size: 11.5px; color: var(--muted); }
.manual-fig-tag { font-family: var(--mono); font-weight: 700; color: var(--accent); margin-right: 4px; }
.manual-callout {
  margin: 10px 0 14px;
  padding: 9px 12px;
  border-radius: 6px;
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  background: #f8fafc;
  break-inside: avoid;
}
.manual-callout.is-tip { border-left-color: var(--ok); }
.manual-callout.is-warn { border-left-color: var(--warn); }
.manual-callout-title { font-size: 12.5px; font-weight: 700; color: var(--ink); margin-bottom: 4px; }
.manual-tutorial {
  margin: 12px 0 18px;
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface);
}
.manual-tutorial-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 8px;
  margin-bottom: 10px;
  border-bottom: 1px solid var(--border-soft);
  break-after: avoid;
}
.manual-tutorial-title { margin: 0; font-size: 14px; font-weight: 800; color: var(--ink); }
.manual-tutorial-tags { display: inline-flex; gap: 6px; flex-wrap: wrap; }
.manual-step-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.manual-step-item {
  display: grid;
  grid-template-columns: 24px minmax(0, 1fr);
  gap: 9px;
  align-items: start;
  width: 100%;
  max-width: 100%;
  box-sizing: border-box;
  padding: 8px 10px;
  border-radius: 6px;
  background: #f8fafc;
  border: 1px solid var(--border-soft);
  overflow: hidden;
  break-inside: avoid;
  page-break-inside: avoid;
}
.manual-step-body {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
}
.manual-step-num {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--accent-soft);
  border: 1px solid var(--accent);
  color: var(--accent);
  font-family: var(--mono);
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.manual-step-body > strong { display: block; margin-bottom: 3px; font-size: 12.5px; color: var(--ink); }
.manual-step-body p { margin: 0; font-size: 12px; }
.manual-step-body .manual-figure.manual-step-figure { margin: 7px 0 2px; padding: 6px; background: var(--surface); }
.manual-step-body .manual-figure.manual-step-figure img { max-height: 86mm; width: auto; max-width: 100%; margin: 0 auto; }
.manual-step-body .manual-figure.manual-step-figure figcaption { margin-top: 4px; font-size: 10.5px; }
.manual-flow-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 10px 0 14px; }
.manual-flow-card {
  padding: 9px 11px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: #f8fafc;
  break-inside: avoid;
}
.manual-flow-step { font-family: var(--mono); font-size: 11px; font-weight: 700; color: var(--accent); margin-bottom: 3px; }
.manual-flow-card strong { display: block; font-size: 12.5px; margin-bottom: 2px; }
.manual-flow-card span { font-size: 11.5px; color: var(--muted); display: block; line-height: 1.45; }
/* PDF 独立目录页 */
.offline-pdf-toc {
  padding: 6mm 0 4mm;
  break-after: page;
  page-break-after: always;
}
.offline-pdf-toc-title {
  margin: 0 0 12pt;
  padding-bottom: 6pt;
  border-bottom: 1.5pt solid var(--accent);
  font-size: 16pt;
  font-weight: 800;
  color: var(--ink);
}
.offline-pdf-toc-list {
  column-count: 2;
  column-gap: 14mm;
  font-size: 9.2pt;
  line-height: 1.65;
}
.offline-pdf-toc-item {
  display: block;
  text-decoration: none;
  color: #334155;
  break-inside: avoid;
}
.offline-pdf-toc-item.is-h2 {
  font-weight: 700;
  color: #0f172a;
  margin-top: 5pt;
}
.offline-pdf-toc-item.is-h3 {
  padding-left: 10pt;
  font-size: 8.6pt;
  color: #475569;
}
@media (max-width: 960px) {
  .offline-layout { grid-template-columns: 1fr; }
  .offline-toc { position: static; height: auto; border-right: 0; border-bottom: 1px solid var(--border); }
  .offline-stage { padding: 12px; }
  .offline-main { width: 100%; padding: 18px; }
}
@media print {
  @page {
    size: A4 portrait;
    margin: 18mm 15mm 19mm 15mm;
    @top-left {
      content: "考察站风-光-氢-储-柴联合规划系统 · 软件说明书 (v3.11)";
      font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
      font-size: 8.5pt;
      color: #64748b;
      border-bottom: 0.5pt solid #cbd5e1;
      padding-bottom: 4pt;
      margin-bottom: 6pt;
    }
    @top-right {
      content: "A4 打印版";
      font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
      font-size: 8.5pt;
      color: #64748b;
      border-bottom: 0.5pt solid #cbd5e1;
      padding-bottom: 4pt;
      margin-bottom: 6pt;
    }
    @bottom-center {
      content: "第 " counter(page) " 页 / 共 " counter(pages) " 页";
      font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
      font-size: 8.5pt;
      color: #475569;
    }
  }
  @page :first {
    @top-left { content: none; border: 0; }
    @top-right { content: none; border: 0; }
    @bottom-center { content: none; }
  }
  html, body { background: #ffffff !important; font-size: 10pt; line-height: 1.6; }
  .offline-layout { display: block; }
  .offline-toc { display: none !important; }
  .offline-stage { padding: 0 !important; }
  .offline-main {
    width: auto !important;
    max-width: none !important;
    min-height: 0 !important;
    padding: 0 !important;
    margin: 0 !important;
    border: 0 !important;
    box-shadow: none !important;
  }
  .manual-hero {
    min-height: 242mm;
    padding: 28mm 14mm 18mm;
    margin: 0;
    display: flex;
    flex-direction: column;
    justify-content: center;
    border-radius: 4pt;
    break-after: page;
    page-break-after: always;
  }
  .manual-hero h1 { font-size: 22pt; margin-bottom: 12pt; }
  .manual-hero-lead { font-size: 11pt; margin-bottom: 16pt; }
  .manual-cover-meta { margin-top: auto; padding-top: 14pt; gap: 10pt; }
  .manual-figure { width: 100% !important; max-width: 100% !important; overflow: hidden !important; }
  .manual-figure-frame { width: 100% !important; max-width: 100% !important; overflow: hidden !important; }
  .manual-figure img { max-height: 98mm; width: 100%; max-width: 100% !important; height: auto; object-fit: contain; margin: 0 auto; }
  .manual-step-body .manual-figure.manual-step-figure img { max-height: 82mm; width: auto; max-width: 100% !important; object-fit: contain; }
  .manual-fig-grid { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }
}
"""


def _extract_article_html(web_root: Path) -> str:
    manual_path = web_root / "manual.html"
    if not manual_path.is_file():
        raise FileNotFoundError(f"未找到说明书源页面: {manual_path}")
    text = manual_path.read_text(encoding="utf-8")
    match = re.search(r'<article\b[^>]*id="manualArticle"[^>]*>(.*?)</article>', text, flags=re.S | re.I)
    if not match:
        raise ValueError("manual.html 中未找到 #manualArticle 正文容器")
    return match.group(1)


def _extract_toc_entries(article_html: str) -> list[tuple[str, str, str]]:
    """提取 (tag, id, plain_text) 列表用于生成离线版侧边目录与 PDF 目录索引。"""
    entries: list[tuple[str, str, str]] = []
    for match in re.finditer(r'<(h2|h3)\b[^>]*id="([^"]+)"[^>]*>(.*?)</\1>', article_html, flags=re.S | re.I):
        tag = match.group(1).lower()
        hid = match.group(2)
        plain = re.sub(r"<[^>]+>", " ", match.group(3))
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        entries.append((tag, hid, plain))
    return entries


def _embed_images_as_base64(article_html: str, web_root: Path) -> str:
    """将 assets/manual/*.png 转换为 Base64 Data URI，保证离线单文件 HTML 断网可见。"""
    def repl(match: re.Match[str]) -> str:
        rel = match.group(1).split("?", 1)[0]
        img_path = (web_root / rel).resolve()
        if not img_path.is_file() or web_root.resolve() not in img_path.parents:
            return match.group(0)
        suffix = img_path.suffix.lower()
        mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/svg+xml" if suffix == ".svg" else "image/png"
        encoded = base64.b64encode(img_path.read_bytes()).decode("ascii")
        return f'src="data:{mime};base64,{encoded}"'

    return re.sub(r'src="(assets/manual/[^"]+)"', repl, article_html)


def _rewrite_images_as_file_uri(article_html: str, web_root: Path) -> str:
    """将图片路径转为绝对 file:/// URI，供无头浏览器高速渲染 PDF。"""
    def repl(match: re.Match[str]) -> str:
        rel = match.group(1).split("?", 1)[0]
        img_path = (web_root / rel).resolve()
        if not img_path.is_file():
            return match.group(0)
        return f'src="{img_path.as_uri()}"'

    return re.sub(r'src="(assets/manual/[^"]+)"', repl, article_html)


def _manual_source_mtime(web_root: Path) -> float:
    latest = 0.0
    for candidate in (web_root / "manual.html", web_root / "scripts" / "build_manual_exports.py"):
        if candidate.is_file():
            latest = max(latest, candidate.stat().st_mtime)
    img_dir = web_root / "assets" / "manual"
    if img_dir.is_dir():
        for p in img_dir.glob("*.png"):
            latest = max(latest, p.stat().st_mtime)
    return latest


def _render_standalone_document(article_html: str, entries: list[tuple[str, str, str]], *, for_pdf: bool = False) -> str:
    toc_links = "\n".join(
        f'<a class="is-{tag}" href="#{html.escape(hid)}">{html.escape(title)}</a>'
        for tag, hid, title in entries
    )
    pdf_body_html = article_html
    if for_pdf:
        # 将独立 A4 目录页插在封面 </header> 之后、第 1 章正文之前
        pdf_toc_items = "\n".join(
            f'<a class="offline-pdf-toc-item is-{tag}" href="#{html.escape(hid)}">{html.escape(title)}</a>'
            for tag, hid, title in entries
        )
        pdf_toc_block = (
            '\n<section class="offline-pdf-toc">'
            '<div class="offline-pdf-toc-title">目 录</div>'
            f'<div class="offline-pdf-toc-list">{pdf_toc_items}</div>'
            "</section>\n"
        )
        if "</header>" in article_html:
            pdf_body_html = article_html.replace("</header>", "</header>" + pdf_toc_block, 1)
        else:
            pdf_body_html = pdf_toc_block + article_html

    filter_script = "" if for_pdf else """
<script>
(() => {
  const input = document.getElementById("offlineTocSearch");
  const links = Array.from(document.querySelectorAll(".offline-toc a"));
  if (input) {
    input.addEventListener("input", () => {
      const q = input.value.trim().toLowerCase();
      links.forEach((a) => { a.style.display = (!q || a.textContent.toLowerCase().includes(q)) ? "" : "none"; });
    });
  }
  const printBtn = document.getElementById("offlinePrintBtn");
  if (printBtn) printBtn.addEventListener("click", () => window.print());
})();
</script>
"""
    body_html = (
        f'<main class="offline-main">{pdf_body_html}</main>'
        if for_pdf
        else (
            '<div class="offline-layout">'
            '<aside class="offline-toc">'
            '<div class="offline-toc-top"><h2>A4 说明书目录</h2><button id="offlinePrintBtn" class="offline-print-btn" type="button">打印 A4</button></div>'
            '<input id="offlineTocSearch" type="search" placeholder="筛选章节...">'
            f"<nav>{toc_links}</nav>"
            "</aside>"
            f'<div class="offline-stage"><main class="offline-main">{article_html}</main></div>'
            "</div>"
        )
    )
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "  <title>考察站风-光-氢-储-柴联合规划系统 · 软件说明书（A4 打印版）</title>\n"
        f"  <style>{OFFLINE_CSS}</style>\n"
        "</head>\n"
        f"<body>\n{body_html}\n{filter_script}\n</body>\n"
        "</html>\n"
    )


def build_offline_html(web_root: Path, *, force: bool = False) -> bytes:
    """构建（或读取最新缓存）完全自包含的单文件离线 HTML 说明书。"""
    web_root = Path(web_root).resolve()
    out_path = web_root / "assets" / "manual" / "power_plan_manual_offline.html"
    src_mtime = _manual_source_mtime(web_root)
    with _EXPORT_LOCK:
        if not force and out_path.is_file() and out_path.stat().st_mtime >= src_mtime:
            return out_path.read_bytes()
        article_html = _extract_article_html(web_root)
        entries = _extract_toc_entries(article_html)
        embedded = _embed_images_as_base64(article_html, web_root)
        full_html = _render_standalone_document(embedded, entries, for_pdf=False)
        data = full_html.encode("utf-8")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        return data


def _find_headless_browser() -> str | None:
    env_bin = os.environ.get("POWER_PLAN_PDF_BROWSER", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    for cmd in ("google-chrome", "chromium", "chromium-browser", "msedge", "chrome"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def build_pdf_bytes(web_root: Path, *, force: bool = False) -> bytes:
    """通过本机无头 Chrome/Edge 将说明书编译为原生中文图文 PDF 并缓存。"""
    web_root = Path(web_root).resolve()
    out_path = web_root / "assets" / "manual" / "power_plan_manual.pdf"
    src_mtime = _manual_source_mtime(web_root)
    with _EXPORT_LOCK:
        if not force and out_path.is_file() and out_path.stat().st_mtime >= src_mtime and out_path.stat().st_size > 1024:
            return out_path.read_bytes()

        browser = _find_headless_browser()
        if not browser:
            if out_path.is_file() and out_path.stat().st_size > 1024:
                return out_path.read_bytes()
            raise RuntimeError("未检测到本机 Chrome 或 Edge 浏览器，无法动态生成 PDF，请使用离线 HTML 或浏览器打印导出。")

        article_html = _extract_article_html(web_root)
        entries = _extract_toc_entries(article_html)
        linked = _rewrite_images_as_file_uri(article_html, web_root)
        doc_html = _render_standalone_document(linked, entries, for_pdf=True)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="power_plan_manual_pdf_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_html = tmp_root / "manual_print.html"
            tmp_pdf = tmp_root / "manual.pdf"
            tmp_profile = tmp_root / "profile"
            tmp_html.write_text(doc_html, encoding="utf-8")

            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={tmp_profile}",
                "--allow-file-access-from-files",
                "--print-to-pdf-no-header",
                f"--print-to-pdf={tmp_pdf}",
                tmp_html.as_uri(),
            ]
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if completed.returncode != 0 or not tmp_pdf.is_file() or tmp_pdf.stat().st_size < 1024:
                raise RuntimeError(
                    f"PDF 导出失败 (code={completed.returncode}): {(completed.stderr or completed.stdout or '').strip()[:300]}"
                )
            pdf_bytes = tmp_pdf.read_bytes()
            out_path.write_bytes(pdf_bytes)
            return pdf_bytes


def build_arg_parser() -> argparse.ArgumentParser:
    """构建软件说明书离线导出构建脚本参数解析器，支持 --workspace 与 --scene。"""
    parser = argparse.ArgumentParser(description="Build offline HTML and PDF manual exports.")
    config.add_workspace_scene_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    config.apply_cli_args(args)
    root = config.PROJECT_ROOT
    html_data = build_offline_html(root, force=True)
    print(f"Built offline HTML: {len(html_data):,} bytes")
    pdf_data = build_pdf_bytes(root, force=True)
    print(f"Built PDF: {len(pdf_data):,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
