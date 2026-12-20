"""Teams HTML <-> Markdown conversion, image sizing, @mention HTML, and CLI output rendering."""

from __future__ import annotations

import json
import os
import re
import struct
import sys
from html import escape, unescape
from html.parser import HTMLParser

from .config import AMS_ROOT, STATE
from .timefmt import normalize, parse_instant

_AMS_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([A-Za-z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _img_attrs(tag_html: str) -> dict[str, str]:
    return {
        m.group(1).lower(): unescape(m.group(2) if m.group(2) is not None else m.group(3))
        for m in _ATTR_RE.finditer(tag_html)
    }


def extract_ams_images(content: str | None) -> list[dict]:
    images = []
    seen = set()
    for match in _AMS_IMG_RE.finditer(content or ""):
        attrs = _img_attrs(match.group(0))
        if "amsimage" not in (attrs.get("itemtype") or "").casefold():
            continue
        itemid = attrs.get("itemid") or ""
        src = attrs.get("src") or ""
        if not itemid:
            m = re.search(r"/objects/([^/]+)/views/", src)
            itemid = m.group(1) if m else ""
        if not itemid or itemid in seen:
            continue
        seen.add(itemid)
        ext = (attrs.get("itemscope") or "png").lower()
        images.append({
            "id": itemid,
            "name": f"{itemid}.{ext}",
            "type": ext,
            "url": src or f"{AMS_ROOT}/{itemid}/views/imgo",
        })
    return images


class _TeamsHtmlReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.bq_stack: list[list[str]] = []
        self.in_pre = False
        self.in_code = False
        self.list_stack: list[list] = []
        self.link_stack: list[list] = []
        self.in_reply_quote = False
        self.reply_sender: list[str] = []
        self.reply_preview: list[str] = []
        self._reply_mode: str | None = None
        self.in_table = False
        self.table_rows: list[list[str]] = []
        self.current_row: list[str] | None = None
        self.current_cell: list[str] | None = None

    def _append(self, text: str) -> None:
        if not text:
            return
        if self.in_reply_quote:
            if self._reply_mode == "sender":
                self.reply_sender.append(text)
            elif self._reply_mode == "preview":
                self.reply_preview.append(text)
            return
        if self.current_cell is not None:
            self.current_cell.append(text)
            return
        if self.link_stack:
            self.link_stack[-1][1].append(text)
            return
        self.out.append(text)

    def _newline(self, count: int = 1) -> None:
        if self.current_cell is not None or self.in_reply_quote or self.link_stack:
            return
        joined = "".join(self.out)
        if not joined.strip():
            return
        trailing = len(joined) - len(joined.rstrip("\n"))
        needed = count - trailing
        if needed > 0:
            self.out.append("\n" * needed)

    def handle_starttag(self, tag, attrs) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if t == "blockquote":
            if "reply" in attr.get("itemtype", "").casefold():
                self.in_reply_quote = True
                self.reply_sender = []
                self.reply_preview = []
                self._reply_mode = None
                return
            self._newline(2)
            self.bq_stack.append(self.out)
            self.out = []
            return
        if self.in_reply_quote:
            itemprop = attr.get("itemprop", "").casefold()
            if itemprop == "mri":
                self._reply_mode = "sender"
            elif itemprop == "preview":
                self._reply_mode = "preview"
            return
        if t == "pre":
            self._newline(2)
            self.in_pre = True
            self.out.append("```\n")
        elif t == "code":
            if not self.in_pre:
                self.in_code = True
                self._append("`")
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._newline(2)
            self._append("#" * min(int(t[1]), 4) + " ")
        elif t == "p":
            if self.current_cell is None and not self.list_stack:
                self._newline(2)
        elif t == "br":
            if self.current_cell is not None:
                self.current_cell.append(" ")
            elif self.in_pre:
                self.out.append("\n")
            else:
                self._newline(1)
        elif t == "hr":
            self._newline(2)
            self.out.append("---")
            self._newline(2)
        elif t in ("strong", "b"):
            self._append("**")
        elif t in ("em", "i"):
            self._append("*")
        elif t in ("s", "del"):
            self._append("~~")
        elif t == "ul":
            self._newline(2 if not self.list_stack else 1)
            self.list_stack.append(["ul", 0])
        elif t == "ol":
            self._newline(2 if not self.list_stack else 1)
            try:
                start = int(attr.get("start") or 1)
            except ValueError:
                start = 1
            self.list_stack.append(["ol", start - 1])
        elif t == "li":
            self._newline(1)
            indent = "  " * max(len(self.list_stack) - 1, 0)
            if self.list_stack and self.list_stack[-1][0] == "ol":
                self.list_stack[-1][1] += 1
                self.out.append(f"{indent}{self.list_stack[-1][1]}. ")
            else:
                self.out.append(f"{indent}- ")
        elif t == "a":
            self.link_stack.append([attr.get("href") or "", []])
        elif t == "table":
            self._newline(2)
            self.in_table = True
            self.table_rows = []
        elif t == "tr" and self.in_table:
            self.current_row = []
        elif t in ("th", "td") and self.current_row is not None:
            self.current_cell = []
        elif t == "img":
            itemtype = attr.get("itemtype", "").casefold()
            alt = attr.get("alt") or ""
            if "amsimage" in itemtype:
                label = f"[图片: {alt}]" if alt and alt not in ("image", "图像") else "[图片]"
                self._append(label)
            elif alt:
                self._append(alt)

    def handle_endtag(self, tag) -> None:
        t = tag.lower()
        if t == "blockquote":
            if self.in_reply_quote:
                sender = " ".join("".join(self.reply_sender).split())
                preview = " ".join("".join(self.reply_preview).split())
                self.in_reply_quote = False
                self._reply_mode = None
                self._newline(2)
                quote = f"> [{sender}]: {preview}" if sender else f"> {preview}"
                self.out.append(quote.strip())
                self._newline(2)
                return
            if self.bq_stack:
                inner = "".join(self.out).strip()
                self.out = self.bq_stack.pop()
                if inner:
                    self._newline(2)
                    self.out.append("\n".join(f"> {line}" if line.strip() else ">" for line in inner.splitlines()))
                    self._newline(2)
            return
        if self.in_reply_quote:
            if t in ("strong", "p"):
                self._reply_mode = None
            return
        if t == "pre":
            if self.out and not self.out[-1].endswith("\n"):
                self.out.append("\n")
            self.out.append("```")
            self.in_pre = False
            self._newline(2)
        elif t == "code":
            if not self.in_pre and self.in_code:
                self._append("`")
                self.in_code = False
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
            if self.current_cell is None and not self.list_stack:
                self._newline(2)
        elif t in ("strong", "b"):
            self._append("**")
        elif t in ("em", "i"):
            self._append("*")
        elif t in ("s", "del"):
            self._append("~~")
        elif t in ("ul", "ol"):
            if self.list_stack:
                self.list_stack.pop()
            self._newline(2 if not self.list_stack else 1)
        elif t == "a" and self.link_stack:
            href, parts = self.link_stack.pop()
            label = "".join(parts).strip()
            if href and label and label != href:
                self._append(f"{label} ({href})")
            else:
                self._append(label or href)
        elif t in ("th", "td") and self.current_cell is not None and self.current_row is not None:
            cell_text = " ".join("".join(self.current_cell).split())
            self.current_row.append(cell_text)
            self.current_cell = None
        elif t == "tr" and self.current_row is not None:
            if self.current_row:
                self.table_rows.append(self.current_row)
            self.current_row = None
        elif t == "table" and self.in_table:
            if self.table_rows:
                for r_idx, row in enumerate(self.table_rows):
                    self.out.append("| " + " | ".join(row) + " |\n")
                    if r_idx == 0 and len(self.table_rows) > 1:
                        self.out.append("| " + " | ".join("---" for _ in row) + " |\n")
            self.in_table = False
            self.table_rows = []
            self._newline(2)

    def handle_data(self, data: str) -> None:
        if self.in_pre:
            self.out.append(data)
            return
        if self.in_reply_quote or self.current_cell is not None or self.link_stack:
            self._append(data.replace("\xa0", " "))
            return
        cleaned = data.replace("\xa0", " ")
        if not cleaned.strip():
            if self.out and not self.out[-1].endswith((" ", "\n")) and "\n" not in cleaned:
                self.out.append(" ")
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", cleaned)
        if not self.out or self.out[-1].endswith(("\n", " ", "> ")):
            collapsed = collapsed.lstrip(" ")
        self.out.append(collapsed)

    def render(self) -> str:
        text = "".join(self.out).strip()
        return re.sub(r"\n{3,}", "\n\n", text)


def strip_html(text: str | None) -> str:
    plain = re.sub(r"<[^>]+>", " ", text or "")
    return " ".join(unescape(plain).split())


def html_to_readable_text(content: str | None) -> str:
    if not (content or "").strip():
        return ""
    parser = _TeamsHtmlReader()
    parser.feed(content)
    parser.close()
    rendered = parser.render()
    return rendered if rendered else strip_html(content)


# --- Image dimensions & inline image HTML ---

def extension_of(path: str) -> str:
    return os.path.splitext(path)[1].lstrip(".").lower()


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(b"\xff\xd8"):
        return None
    index = 2
    while index < len(data) - 8:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack(">HH", data[index + 5 : index + 9])
            return width, height
        if marker in (0xD8, 0xD9):
            index += 2
            continue
        if index + 4 > len(data):
            break
        segment = struct.unpack(">H", data[index + 2 : index + 4])[0]
        if segment < 2:
            break
        index += 2 + segment
    return None


def image_pixels(data: bytes, ext: str) -> tuple[int, int] | None:
    if ext == "png" and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return width, height
    if ext == "gif" and data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return width, height
    if ext in ("jpg", "jpeg"):
        return jpeg_size(data)
    return None


def display_box(data: bytes, ext: str) -> tuple[str, str]:
    found = image_pixels(data, ext)
    if not found or not found[0] or not found[1]:
        return "250", "250"
    width, height = found
    shown = width * 250 / height
    text = f"{shown:.2f}".rstrip("0").rstrip(".")
    return text or "0", "250"


def image_html(object_id: str, ext: str, data: bytes) -> str:
    width, height = display_box(data, ext)
    safe_ext = escape(ext or "png", quote=True)
    return (
        f'<img src="{AMS_ROOT}/{object_id}/views/imgo" '
        f'itemtype="http://schema.skype.com/AMSImage" itemscope="{safe_ext}" '
        f'width="{width}" height="{height}" alt="图像" '
        f'id="x_{object_id}" itemid="{object_id}">'
    )


# --- Markdown -> Teams HTML & @mentions ---

def caption_html(text: str) -> str:
    body = escape(text.strip("\n"))
    body = body.replace("\r\n", "\n").replace("\n", "<br>\n")
    return f"<p>{body}</p>" if body.strip() else ""


_MD_FENCE_RE = re.compile(r"^\s*(```|~~~)\s*([A-Za-z0-9_+-]*)\s*$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_MD_HR_RE = re.compile(r"^\s*(?:-\s*-\s*-+|\*\s*\*\s*\*+|_\s*_\s*_+)\s*$")
_MD_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_MD_UL_RE = re.compile(r"^([ ]*)([-*+])\s+(.+)$")
_MD_OL_RE = re.compile(r"^([ ]*)(\d+)\.\s+(.+)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)*\s*\|?\s*$")
_MD_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)\)")
_MD_URL_RE = re.compile(r"https?://[^\s<>\"'\x00]+")


def _apply_inline_emphasis(text: str) -> str:
    escaped = escape(text, quote=False)
    escaped = re.sub(r"~~(.+?)~~", r"<s>\1</s>", escaped)
    escaped = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", escaped)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<![0-9A-Za-z_])__(.+?)__(?![0-9A-Za-z_])", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", escaped)
    escaped = re.sub(r"(?<![0-9A-Za-z_])_([^_\n]+?)_(?![0-9A-Za-z_])", r"<em>\1</em>", escaped)
    return escaped


def render_inline_markdown(text: str) -> str:
    cleaned = (text or "").replace("\x00", "")
    tokens: list[str] = []

    def stash(html_fragment: str) -> str:
        key = f"\x00MD{len(tokens)}\x00"
        tokens.append(html_fragment)
        return key

    def restore(value: str) -> str:
        prev = None
        while prev != value:
            prev = value
            value = re.sub(r"\x00MD(\d+)\x00", lambda m: tokens[int(m.group(1))], value)
        return value

    step1 = _MD_CODE_RE.sub(lambda m: stash(f"<code>{escape(m.group(2), quote=False)}</code>"), cleaned)

    def replace_link(match) -> str:
        label_html = restore(_apply_inline_emphasis(match.group(1)))
        href = escape(match.group(2), quote=True)
        return stash(f'<a href="{href}">{label_html}</a>')

    step2 = _MD_LINK_RE.sub(replace_link, step1)

    def replace_url(match) -> str:
        raw_url = match.group(0)
        trimmed = raw_url.rstrip(".,;:!?]}，。；！")
        while trimmed.endswith(")") and trimmed.count(")") > trimmed.count("("):
            trimmed = trimmed[:-1]
        trailing = raw_url[len(trimmed):]
        if not trimmed:
            return raw_url
        href = escape(trimmed, quote=True)
        return stash(f'<a href="{href}">{escape(trimmed, quote=False)}</a>') + trailing

    step3 = _MD_URL_RE.sub(replace_url, step2)
    return restore(_apply_inline_emphasis(step3))


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", stripped)]


def _parse_table_alignments(sep_line: str) -> list[str]:
    alignments = []
    for cell in _split_table_row(sep_line):
        c = cell.strip()
        left = c.startswith(":")
        right = c.endswith(":")
        alignments.append("center" if (left and right) else "right" if right else "left" if left else "")
    return alignments


def _is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    header_line, sep_line = lines[index], lines[index + 1]
    if "|" not in header_line or "|" not in sep_line or not _MD_TABLE_SEP_RE.match(sep_line):
        return False
    headers = _split_table_row(header_line)
    seps = _split_table_row(sep_line)
    return len(headers) >= 2 and len(headers) == len(seps)


def _is_block_boundary(lines: list[str], index: int) -> bool:
    line = lines[index]
    if not line.strip():
        return True
    if _MD_FENCE_RE.match(line) or _MD_HEADING_RE.match(line) or _MD_HR_RE.match(line):
        return True
    if _MD_QUOTE_RE.match(line) or _MD_UL_RE.match(line) or _MD_OL_RE.match(line):
        return True
    return _is_table_start(lines, index)


def _match_list_item(line: str):
    ul = _MD_UL_RE.match(line)
    if ul:
        return len(ul.group(1)), "ul", ul.group(3), None
    ol = _MD_OL_RE.match(line)
    if ol:
        return len(ol.group(1)), "ol", ol.group(3), int(ol.group(2))
    return None


def _format_task_item(text: str) -> str:
    m = re.match(r"^\[([ xX])\]\s+(.+)$", text)
    if not m:
        return text
    mark = "☑" if m.group(1).lower() == "x" else "☐"
    return f"{mark} {m.group(2)}"


def _parse_list(lines: list[str], start: int, base_indent: int, kind: str) -> tuple[str, int]:
    items = []
    index = start
    start_num = None
    while index < len(lines):
        matched = _match_list_item(lines[index])
        if not matched or matched[0] != base_indent or matched[1] != kind:
            break
        if start_num is None and kind == "ol":
            start_num = matched[3]
        item_lines = [_format_task_item(matched[2])]
        index += 1
        nested_parts = []
        while index < len(lines):
            if not lines[index].strip():
                look = index + 1
                while look < len(lines) and not lines[look].strip():
                    look += 1
                next_match = _match_list_item(lines[look]) if look < len(lines) else None
                if next_match and next_match[0] > base_indent:
                    index = look
                    continue
                break
            sub_match = _match_list_item(lines[index])
            if sub_match:
                if sub_match[0] > base_indent:
                    sub_html, index = _parse_list(lines, index, sub_match[0], sub_match[1])
                    nested_parts.append(sub_html)
                    continue
                break
            if _is_block_boundary(lines, index):
                break
            if len(lines[index]) - len(lines[index].lstrip(" ")) <= base_indent:
                break
            item_lines.append(lines[index].strip())
            index += 1
        body_html = "<br>\n".join(render_inline_markdown(part) for part in item_lines)
        items.append(f"<li>{body_html}{''.join(nested_parts)}</li>")
    open_tag = f'<ol start="{start_num}">' if kind == "ol" and start_num is not None and start_num != 1 else f"<{kind}>"
    return f"{open_tag}\n" + "\n".join(items) + f"\n</{kind}>", index


def markdown_to_teams_html(text: str) -> str:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized.strip():
        return ""
    lines = normalized.split("\n")
    blocks = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = _MD_FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            index += 1
            code_lines = []
            while index < total and not re.match(rf"^\s*{re.escape(marker)}\s*$", lines[index]):
                code_lines.append(lines[index])
                index += 1
            if index < total:
                index += 1
            blocks.append(f"<pre><code>{escape(chr(10).join(code_lines), quote=False)}</code></pre>")
            continue
        heading = _MD_HEADING_RE.match(line)
        if heading:
            level = min(len(heading.group(1)), 4)
            blocks.append(f"<h{level}>{render_inline_markdown(heading.group(2))}</h{level}>")
            index += 1
            continue
        if _MD_HR_RE.match(line):
            blocks.append("<hr>")
            index += 1
            continue
        if _MD_QUOTE_RE.match(line):
            quote_lines = []
            while index < total:
                qm = _MD_QUOTE_RE.match(lines[index])
                if not qm:
                    break
                quote_lines.append(qm.group(1))
                index += 1
            paras, current = [], []
            for ql in quote_lines:
                if not ql.strip():
                    if current:
                        paras.append("<p>" + "<br>\n".join(render_inline_markdown(p) for p in current) + "</p>")
                        current = []
                else:
                    current.append(ql)
            if current:
                paras.append("<p>" + "<br>\n".join(render_inline_markdown(p) for p in current) + "</p>")
            blocks.append("<blockquote>" + "".join(paras or ["<p></p>"]) + "</blockquote>")
            continue
        if _is_table_start(lines, index):
            headers = _split_table_row(lines[index])
            aligns = _parse_table_alignments(lines[index + 1])
            index += 2
            rows = []
            while index < total and "|" in lines[index] and lines[index].strip():
                if _is_block_boundary(lines, index) and not lines[index].lstrip().startswith("|"):
                    break
                cells = _split_table_row(lines[index])
                if len(cells) < len(headers):
                    cells.extend([""] * (len(headers) - len(cells)))
                rows.append(cells[: len(headers)])
                index += 1

            def _align_attr(col_idx: int) -> str:
                align = aligns[col_idx] if col_idx < len(aligns) else ""
                return f' style="text-align:{align}"' if align else ""

            head_html = "".join(f"<th{_align_attr(i)}>{render_inline_markdown(c)}</th>" for i, c in enumerate(headers))
            body_html = "".join(
                "<tr>" + "".join(f"<td{_align_attr(i)}>{render_inline_markdown(c)}</td>" for i, c in enumerate(r)) + "</tr>"
                for r in rows
            )
            blocks.append(f"<table><thead><tr>{head_html}</tr></thead><tbody>{body_html}</tbody></table>")
            continue
        list_match = _match_list_item(line)
        if list_match:
            list_html, index = _parse_list(lines, index, list_match[0], list_match[1])
            blocks.append(list_html)
            continue
        para_lines = [line]
        index += 1
        while index < total and not _is_block_boundary(lines, index):
            para_lines.append(lines[index])
            index += 1
        blocks.append("<p>" + "<br>\n".join(render_inline_markdown(p) for p in para_lines) + "</p>")
    return "\n".join(blocks)


def render_message_body(text: str, fmt: str = "markdown", require_html: bool = False) -> tuple[str, str]:
    selected = (fmt or "markdown").lower()
    if selected == "text":
        if require_html:
            return "RichText/Html", caption_html(text)
        return "Text", text
    if selected == "html":
        return "RichText/Html", text.strip()
    return "RichText/Html", markdown_to_teams_html(text)


def mention_span_html(itemid: int, display_name: str) -> str:
    return (
        f'<span itemtype="http://schema.skype.com/Mention" itemscope="" itemid="{itemid}">'
        f"{escape(display_name)}</span>"
    )


def apply_mentions_html(body_html: str, mentions: list[dict]) -> str:
    if not mentions:
        return body_html
    result = body_html or ""
    prepended = []
    for item in mentions:
        span = mention_span_html(item["itemid"], item["displayName"])
        short_name = item["displayName"].partition(",")[0].strip()
        candidates = []
        for candidate in (item["displayName"], short_name, item["query"]):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        replaced = False
        for candidate in candidates:
            pattern = re.compile(r"@" + re.escape(escape(candidate)), flags=re.IGNORECASE)
            new_result, count = pattern.subn(lambda _m, s=span: s, result, count=1)
            if count:
                result = new_result
                replaced = True
                break
        if not replaced:
            prepended.append(span)
    if prepended:
        joined = "&nbsp;".join(prepended)
        if re.match(r"^\s*<p(?:\s[^>]*)?>", result, flags=re.IGNORECASE):
            result = re.sub(
                r"^(\s*<p(?:\s[^>]*)?>)",
                lambda m: m.group(1) + joined + "&nbsp;",
                result,
                count=1,
                flags=re.IGNORECASE,
            )
        elif result:
            result = f"<p>{joined}&nbsp;{result}</p>"
        else:
            result = f"<p>{joined}</p>"
    return result


# --- CLI output formatting ---

def _format_text_error(payload: dict) -> str:
    head = f"[error:{payload['error']}] {payload.get('message') or ''}".rstrip()
    if payload.get("aadsts"):
        # Text mode keeps the Entra ID reason as well: its code and first sentence, cut to one line.
        reason = " ".join(str(payload.get("error_description") or "").split())[:160]
        head += f" [{payload['aadsts']}: {reason}]" if reason else f" [{payload['aadsts']}]"
    lines = [head]
    for key in ("matches", "accounts", "signed_in", "files"):
        items = payload.get(key)
        if isinstance(items, list) and items:
            lines.append(f"{key}:")
            for item in items:
                if isinstance(item, dict):
                    lines.append("  - " + ", ".join(f"{k}={v}" for k, v in item.items() if v not in ("", None)))
                else:
                    lines.append(f"  - {item}")
    return "\n".join(lines)


def _format_message_block(msg: dict) -> str:
    header = f"[{msg.get('sent_at') or ''}] {msg.get('sender') or '(unknown)'}"
    if msg.get("id"):
        header += f" (id:{msg['id']})"
    if msg.get("chat") and not msg.get("_hide_chat"):
        header += f" [{msg['chat']}]"
    lines = [header]
    body = (msg.get("text") or "").strip("\n")
    if body:
        for line in body.splitlines():
            lines.append(f"  {line}")
    for f in msg.get("files") or []:
        lines.append(f"  [file] {f.get('name') or '?'} ({f.get('type') or 'file'}) -> {f.get('url') or ''}")
    for img in msg.get("images") or []:
        lines.append(f"  [image] {img.get('name') or img.get('id') or 'image'} ({img.get('type') or 'img'})")
    return "\n".join(lines)


def _format_brief(payload):
    source = payload.get("source","archive")
    if source == "live":
        label = f"Live sample · {payload['chats_scanned']} chats · {payload['pages_scanned']} pages"
    else:
        label = f"Archive · {payload['freshness']} · age {payload.get('poll_age_sec')}s"
    if payload.get("withheld"):
        return label + " · results withheld"
    if payload.get("scope"):
        label += " · " + str(next(iter(payload["scope"].values())))
    lines = [label]
    if "count" in payload:
        lines.append(f"{payload['count']} {payload['unit']}")
    elif "summary" in payload:
        lines.append("  ".join(f"{key}={value}" for key,value in payload["summary"].items()))
    else:
        for row in payload.get("rows",[]):
            cells = [f"{key}={value}" for key,value in row.items() if key not in ("text","truncated")]
            if "text" in row:
                cells.append(row["text"] + ("…" if row.get("truncated") else ""))
            lines.append("  ".join(cells))
        if not payload.get("rows"):
            lines.append("No matches")
    if payload.get("has_more"):
        lines.append("More results available")
    return "\n".join(lines)


def _meeting_time_label(meeting: dict) -> str:
    """Compact local range; all-day events show their dates."""
    start, end = meeting.get("start"), meeting.get("end")
    if not start or not end:
        return "no time"
    if meeting.get("is_all_day"):
        return f"all-day {start}" if start == end else f"all-day {start} -> {end}"
    first, last = parse_instant(start), parse_instant(end)
    if first is None or last is None:
        return f"{start} -> {end}"
    clock = "%H:%M:%S" if first.second or last.second else "%H:%M"
    first_day, last_day = first.date().isoformat(), last.date().isoformat()
    tail = f"{last_day} {last:{clock}}" if first_day != last_day else f"{last:{clock}}"
    return f"{first_day} {first:{clock}} -> {tail} {start[-6:]}"


def format_text_output(payload) -> str:
    if not isinstance(payload, dict):
        return str(payload)
    if "error" in payload:
        return _format_text_error(payload)
    if payload.get("engine") == "brief":
        return _format_brief(payload)
    if (
        payload.get("sink")
        or ("counts" in payload and "db_path" in payload)
        or ("by" in payload and ("rows" in payload or "summary" in payload))
        or ("columns" in payload and "rows" in payload)
        or (payload.get("operation") in ("sink-doctor", "sink-migrate"))
        or (payload.get("mode") in ("incremental", "scheduled", "backfill") and "db_path" in payload)
    ):
        from . import sink as sink_mod
        formatted = sink_mod.format_sink_text(payload)
        if formatted is not None:
            return formatted
    if "accounts" in payload and "upn" in payload:
        src_tag = f" [source={payload['source']}]" if payload.get("source") else ""
        lines = [f"Default: {payload.get('upn')} ({payload.get('name') or ''}){src_tag}"]
        for acc in payload.get("accounts") or []:
            mark = "*" if acc.get("default") else " "
            lines.append(
                f"{mark} {acc.get('upn')} | {acc.get('name') or ''} | {acc.get('region') or ''} "
                f"| chat={acc.get('chat_expires_in_min')}m profile={acc.get('profile_expires_in_min')}m"
            )
        if payload.get("sso_expires_in_days") is not None:
            age_part = f" (last 2FA/SSO ~{payload['sso_age_days']}d ago)" if payload.get("sso_age_days") is not None else ""
            lines.append(f"SSO (ESTSAUTHPERSISTENT): ~{payload['sso_expires_in_days']}d cookie left{age_part}")
        if "sign_in_window_days_left" in payload:
            left = payload["sign_in_window_days_left"]
            if left is None:
                lines.append("Sign-in window: unknown (the current tokens carry no auth_time)")
            else:
                state = "EXPIRED" if left <= 0 else f"{left}d left"
                lines.append(f"Sign-in window: {state}, expires {payload.get('sign_in_window_expires_at')} (run 'ms-teams login' when expired)")
        if payload.get("token_source") and payload.get("token_source") != payload.get("source"):
            lines.append(f"Active tokens: {payload['token_source']}")
        sp_sessions = payload.get("sharepoint_sessions") or []
        if sp_sessions:
            sp_desc = ", ".join(f"{s['host']} ({s['expires_in_hours']}h)" for s in sp_sessions)
            lines.append(f"SharePoint (SPOIDCRL): {sp_desc}")
        return "\n".join(lines)
    if "unread_chats" in payload and "mentions" in payload:
        lines = [f"Inbox for {payload.get('account', '')}:"]
        unread = payload.get("unread_chats") or []
        lines.append(f"Unread chats ({len(unread)}):")
        if not unread:
            lines.append("  (none)")
        for c in unread:
            lines.append(f"  [UNREAD] [{c.get('at') or ''}] {c.get('title') or '(untitled)'} ({c.get('kind')}) <{c.get('id')}>")
            if c.get("preview"):
                sender = f"{c['last_from']}: " if c.get("last_from") else ""
                lines.append(f"    {sender}{c['preview']}")
        mentions = payload.get("mentions") or []
        lines.append(f"Recent mentions ({len(mentions)}):")
        if not mentions:
            lines.append("  (none)")
        for m in mentions:
            lines.append(f"  [{m.get('sent_at') or ''}] {m.get('sender') or '(unknown)'} (id:{m.get('id') or ''}) [{m.get('source_chat') or m.get('chat') or ''}]")
            preview = (m.get("text") or "").strip().splitlines()
            if preview:
                lines.append(f"    {preview[0][:140]}")
        meetings = payload.get("meetings") or []
        lines.append(f"Upcoming meetings ({len(meetings)}):")
        if not meetings:
            lines.append("  (none)")
        for m in meetings:
            lines.append(
                f"  [{_meeting_time_label(m)}] {m.get('subject')} ({m.get('organizerName') or ''})"
                + (f" | chat={m['chat']}" if m.get("chat") else "")
            )
        if payload.get("errors"):
            lines.append("Errors: " + ", ".join(f"{e.get('section')}:{e.get('error')}" for e in payload["errors"]))
        return "\n".join(lines)
    if "chats" in payload:
        chats = payload.get("chats") or []
        if not chats:
            return "(no chats)"
        lines = []
        for c in chats:
            flag = "[UNREAD] " if c.get("unread") else ""
            lines.append(f"{flag}[{c.get('at') or ''}] {c.get('title') or '(untitled)'} ({c.get('kind')}) <{c.get('id')}>")
            if c.get("preview"):
                sender = f"{c['last_from']}: " if c.get("last_from") else ""
                lines.append(f"  {sender}{c['preview']}")
        return "\n".join(lines)
    if "messages" in payload and not payload.get("ok"):
        msgs = payload.get("messages") or []
        header = f"Account: {payload.get('account', '')}"
        for k, label in (("chat", "Chat"), ("feed", "Feed"), ("query", "Query")):
            if payload.get(k):
                header += f" | {label}: {payload[k]}"
        lines = [header]
        if not msgs:
            lines.append("(no messages)")
        else:
            for msg in msgs:
                lines.append(_format_message_block({**msg, "_hide_chat": bool(payload.get("chat"))}))
        if payload.get("next_cursor"):
            lines.append(f"next_cursor: {payload['next_cursor']}")
        return "\n".join(lines)
    if "saved" in payload:
        lines = [f"Account: {payload.get('account', '')} | Message: {payload.get('message', '')}"]
        for item in payload.get("saved") or []:
            tag = "dry-run" if payload.get("dry_run") else "saved"
            lines.append(f"[{tag}] {item.get('name')} ({item.get('kind')}, {item.get('size', item.get('size_bytes', '?'))} bytes) -> {item.get('path')}")
        return "\n".join(lines)
    if "files" in payload and "scanned" in payload:
        items = payload.get("files") or []
        lines = [f"Account: {payload.get('account', '')} | Chat: {payload.get('chat', '')} | Scanned: {payload.get('scanned', 0)}"]
        if not items:
            lines.append("(no files)")
        for item in items:
            lines.append(f"[{item.get('kind', 'file')}] {item.get('name')} ({item.get('type') or '?'}) msg={item.get('message')} at={item.get('sent_at') or ''}")
            if item.get("url"):
                lines.append(f"  {item['url']}")
        if payload.get("next_cursor"):
            lines.append(f"next_cursor: {payload['next_cursor']}")
        return "\n".join(lines)
    if "result" in payload and isinstance(payload["result"], dict):
        res = payload["result"]
        if "text" in res and "sender" in res:
            return _format_message_block(res)
        if "members" in res and isinstance(res["members"], list):
            members = res["members"]
            lines = [f"Chat: {payload.get('chat', '')} | Members: {len(members)}"]
            for m in members:
                if isinstance(m, dict):
                    parts = [m.get("name") or m.get("display_name") or m.get("id") or "(unknown)"]
                    if m.get("email"):
                        parts.append(m["email"])
                    if m.get("role"):
                        parts.append(f"role={m['role']}")
                    if m.get("object_id"):
                        parts.append(f"oid={m['object_id']}")
                    lines.append("  " + " | ".join(parts))
            return "\n".join(lines)
        if "kind" in res and "id" in res and "title" in res:
            flag = "[UNREAD] " if res.get("unread") else ""
            lines = [f"{flag}{res.get('title') or '(untitled)'} ({res.get('kind')}) <{res.get('id')}>"]
            if res.get("email"):
                lines.append(f"  email: {res['email']}")
            if res.get("at"):
                lines.append(f"  last_at: {res['at']}")
            if res.get("preview"):
                sender = f"{res['last_from']}: " if res.get("last_from") else ""
                lines.append(f"  last: {sender}{res['preview']}")
            return "\n".join(lines)
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if "people" in payload and not payload.get("ok"):
        people = payload.get("people") or []
        return "\n".join(
            f"{p.get('name')} | {p.get('email') or p.get('upn')} | oid={p.get('object_id')} | {p.get('account')}"
            for p in people
        ) or "(no people)"
    if "links" in payload:
        links = payload.get("links") or []
        return "\n".join(f"[{l.get('sent_at') or ''}] {l.get('sender') or ''}: {l.get('url')}" for l in links) or "(no links)"
    if "meetings" in payload:
        meetings = payload.get("meetings") or []
        return "\n".join(
            f"[{_meeting_time_label(m)}] {m.get('subject')} ({m.get('organizerName') or ''})"
            + (f" | chat={m['chat']}" if m.get("chat") else "")
            for m in meetings
        ) or "(no meetings)"
    if "folders" in payload:
        folders = payload.get("folders") or []
        if not folders:
            return "(no folders)"
        lines = [f"Account: {payload.get('account', '')} | Folders: {len(folders)}"]
        for f in folders:
            star = "*" if f.get("is_favorite") else "-"
            lines.append(f"  {star} {f.get('name')} ({f.get('folder_type')}) | chats={f.get('count', 0)}")
        return "\n".join(lines)
    if "teams" in payload:
        lines = []
        for team in payload.get("teams") or []:
            lines.append(f"Team: {team.get('name')} <{team.get('id')}>")
            for ch in team.get("recent_channels") or []:
                lines.append(f"  # {ch.get('name')} <{ch.get('id')}> last_seen={ch.get('last_seen')}")
        return "\n".join(lines) or "(no teams)"
    if "channels" in payload:
        return "\n".join(f"# {c.get('name')} <{c.get('id')}> ({c.get('type')})" for c in payload.get("channels") or []) or "(no channels)"
    if payload.get("ok"):
        prefix = "[dry-run]" if payload.get("dry_run") else "[ok]"
        summary = f"{prefix} account={payload.get('account') or payload.get('organizer') or ''}"
        for k, label in (("chat", "chat"), ("operation", "op"), ("format", "format")):
            if payload.get(k):
                summary += f" {label}={payload[k]}"
        lines = [summary]
        for msg in payload.get("messages") or []:
            line = f"  sent kind={msg.get('kind')} status={msg.get('status')}"
            if msg.get("id"):
                line += f" id={msg['id']}"
            lines.append(line)
            for uf in msg.get("uploaded_files") or []:
                lines.append(f"    file={uf.get('name')} ({uf.get('size')} bytes) -> {uf.get('url')}")
        if payload.get("join_url"):
            lines.append(f"  join_url={payload['join_url']}")
        return "\n".join(lines)
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def emit(payload, code: int = 0) -> None:
    payload = normalize(payload)
    if STATE.output_mode == "pretty":
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
        sys.stdout.write("\n")
    elif STATE.output_mode == "text":
        sys.stdout.write(format_text_output(payload).rstrip("\n") + "\n")
    else:
        compact = isinstance(payload, dict) and (
            payload.get("engine") in ("batch", "brief") or payload.get("unchanged") is True
            or (payload.get("engine") == "recent" and "columns" in payload)
        )
        json.dump(payload, sys.stdout, ensure_ascii=False, default=str,
                  separators=(",", ":") if compact else None)
        sys.stdout.write("\n")
    raise SystemExit(code)
