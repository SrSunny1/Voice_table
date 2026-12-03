import html
import io
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import quote

from dotenv import dotenv_values
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .store import ROOT, template_definition, DraftError

FONT_LOCK = Lock()


def display(field, value):
    if value is None:
        return "—"
    if field["type"] == "money":
        return f"{value:.2f} 元"
    return str(value)


def html_file(template, snap):
    esc = html.escape
    title = esc(template["title"])
    rows = "".join(f'<tr><th scope="row">{esc(f["label"])}</th><td>{esc(display(f, snap["values"][f["id"]]))}</td></tr>'
                   for f in template["fields"])
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>*{{box-sizing:border-box}}body{{max-width:850px;margin:3em auto;padding:0 1.4em;color:#172e34;font:16px/1.6 system-ui,sans-serif}}h1{{font-size:26px}}table{{width:100%;border-collapse:collapse;table-layout:fixed}}th,td{{text-align:left;border:1px solid #cbd8d7;padding:10px;white-space:pre-wrap;overflow-wrap:anywhere}}th{{background:#eef4f2;width:28%}}@page{{size:A4;margin:16mm}}</style><h1>{title}</h1><table>{rows}</table></html>""".encode()


@lru_cache(maxsize=1)
def select_font():
    files = [os.environ.get("FORM_CJK_FONT") or dotenv_values(ROOT / ".env").get("FORM_CJK_FONT"), "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
             "C:/Windows/Fonts/simsun.ttc", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"]
    with FONT_LOCK:
        for file in files:
            if file and Path(file).is_file():
                pdfmetrics.registerFont(TTFont("FormCJK", file))
                return "FormCJK"
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        return "STSong-Light"


def wrap(text, width, font, size):
    lines = []
    for paragraph in text.expandtabs(4).split("\n"):
        line, used = "", 0
        for char in paragraph:
            advance = pdfmetrics.stringWidth(char, font, size)
            if line and used + advance > width:
                lines.append(line)
                line, used = "", 0
            line += char
            used += advance
        lines.append(line)
    return lines


def pdf_file(template, snap):
    buffer, font = io.BytesIO(), select_font()
    canvas = Canvas(buffer, pagesize=A4)
    canvas.setTitle(template["title"])
    width, height = A4
    left, right, bottom, label_width, leading = 44, width-44, 55, 112, 16

    def header():
        canvas.setFillColor(colors.HexColor("#193740"))
        canvas.setFont(font, 22)
        title_lines = wrap(template["title"], right-left, font, 22)
        for offset, line in enumerate(title_lines):
            canvas.drawString(left, height-62-offset*27, line)
        title_bottom = height-62-(len(title_lines)-1)*27
        canvas.setFont(font, 10)
        canvas.drawRightString(right, 31, f"第 {canvas.getPageNumber()} 页")
        return title_bottom-20

    y = header()
    for field in template["fields"]:
        lines = wrap(display(field, snap["values"][field["id"]]), right-left-label_width-22, font, 10.5)
        label_lines = wrap(field["label"], label_width-18, font, 10.5)
        lines.extend([""] * (len(label_lines)-len(lines)))
        index = 0
        while index < len(lines):
            count = min(len(lines)-index, int((y-bottom-14)//leading))
            if count <= 0:
                canvas.showPage()
                y = header()
                continue
            row_height = 14 + count*leading
            canvas.setFillColor(colors.HexColor("#EDF4F2"))
            canvas.rect(left, y-row_height, label_width, row_height, fill=1, stroke=0)
            canvas.setStrokeColor(colors.HexColor("#C8D8D3"))
            canvas.rect(left, y-row_height, right-left, row_height, fill=0, stroke=1)
            canvas.setFillColor(colors.HexColor("#193740"))
            canvas.setFont(font, 10.5)
            labels = label_lines[index:index+count]
            if not labels:
                labels = wrap(field["label"] + "（续）", label_width-18, font, 10.5)[:count]
            for offset, line in enumerate(labels):
                canvas.drawString(left+9, y-20-offset*leading, line)
            for offset, line in enumerate(lines[index:index+count]):
                canvas.drawString(left+label_width+10, y-20-offset*leading, line)
            y -= row_height
            index += count
    canvas.save()
    return buffer.getvalue()


def export(snap, kind):
    template = snap.get("template") or template_definition(snap["templateId"])
    if not template:
        raise DraftError("请先确定表单类型。")
    if kind == "json":
        document = {key: snap[key] for key in ("draftId", "templateId", "name", "status", "values") if key in snap}
        if "template" in snap:
            document["template"] = {key: value for key, value in template.items() if key != "version"}
        body, mime = json.dumps(document, indent=2, ensure_ascii=False).encode(), "application/json"
    elif kind == "html":
        body, mime = html_file(template, snap), "text/html"
    elif kind == "pdf":
        body, mime = pdf_file(template, snap), "application/pdf"
    else:
        raise DraftError("不支持该导出格式。", 404)
    stem = re.sub(r'[<>:"/\\|?*]', "_", snap.get("name", template["title"])).strip(" .")
    stem = stem.encode("utf-8")[:200].decode("utf-8", errors="ignore") or template["title"]
    name = f"{stem}.{kind}"
    return body, mime, "attachment; filename*=UTF-8''" + quote(name)
