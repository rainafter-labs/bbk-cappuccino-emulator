from __future__ import annotations

import html
import html.parser
import io
import re
import urllib.parse

from PIL import Image

_RE_HTML_HTTPS_ATTR = re.compile(
    rb"""((?:href|src|action)\s*=\s*["']?)https://""",
    re.IGNORECASE,
)
_RE_CT_CHARSET = re.compile(r"""charset\s*=\s*["']?([A-Za-z0-9._-]+)""", re.IGNORECASE)
_RE_META_CHARSET = re.compile(
    r"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)

_XHTML_MP_HEADER = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<!DOCTYPE html PUBLIC "-//WAPFORUM//DTD XHTML Mobile 1.0//EN" '
    '"http://www.wapforum.org/DTD/xhtml-mobile10.dtd">\n'
    '<html xmlns="http://www.w3.org/1999/xhtml">\n'
)
_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "canvas",
    "iframe",
    "template",
    "video",
    "audio",
    "object",
    "embed",
}
_VOID_TAGS = {"br", "hr", "img", "input"}
_ALLOWED_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "div",
    "br",
    "hr",
    "a",
    "img",
    "form",
    "input",
    "select",
    "option",
    "button",
    "ul",
    "ol",
    "li",
    "table",
    "tr",
    "td",
    "th",
    "b",
    "strong",
    "i",
    "em",
    "span",
}
_ALLOWED_ATTRS: dict[str, set[str]] = {
    "a": {"href"},
    "img": {"src", "alt"},
    "form": {"action", "method"},
    "input": {"type", "name", "value", "size"},
    "select": {"name"},
    "option": {"value"},
    "button": {"name"},
}


class ImageTooLargeError(ValueError):
    """Raised when an upstream image exceeds the configured pixel ceiling."""


def _normalize_charset(name: str) -> str:
    low = name.strip().lower()
    if low in ("gb2312", "gbk", "x-gbk", "cp936"):
        return "gb18030"
    if low in ("utf8", "utf-8"):
        return "utf-8"
    return low


def _decode_html_bytes(raw: bytes, content_type: str) -> str:
    """Decode raw HTML/XHTML bytes honoring HTTP/meta charset or UTF-8/GB18030 fallbacks."""
    m = _RE_CT_CHARSET.search(content_type)
    candidates: list[str] = []
    if m:
        candidates.append(_normalize_charset(m.group(1)))
    sniff = raw[:2048].decode("ascii", errors="ignore")
    mm = _RE_META_CHARSET.search(sniff)
    if mm:
        cs = _normalize_charset(mm.group(1))
        if cs not in candidates:
            candidates.append(cs)
    for fallback in ("utf-8", "gb18030"):
        if fallback not in candidates:
            candidates.append(fallback)

    for enc in candidates:
        try:
            return raw.decode(enc, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode(candidates[0], errors="replace")


def _sanitize_url_attr(val: str, base_url: str) -> str | None:
    """Resolve relative/protocol URLs and downgrade https:// -> http:// for 2009 browsers."""
    clean = val.strip()
    if not clean:
        return None
    low = clean.lower()
    if low.startswith(("javascript:", "vbscript:", "data:")):
        return None
    if base_url:
        try:
            clean = urllib.parse.urljoin(base_url, clean)
        except ValueError:
            pass
    elif clean.startswith("//"):
        clean = "http:" + clean
    if clean.lower().startswith("https://"):
        clean = "http://" + clean[8:]
    return clean


class _FeaturePhoneHtmlTranscoder(html.parser.HTMLParser):
    """Stream HTML5 into compact, well-formed XHTML Mobile 1.0 safe for 2009 feature-phone browsers."""

    MAX_BODY_BYTES = 40_000
    MAX_IMAGES = 12

    def __init__(self, base_url: str = "", *, max_body_bytes: int | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.max_body_bytes = self.MAX_BODY_BYTES if max_body_bytes is None else max_body_bytes
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False
        self._title_parts: list[str] = []
        self._body_chunks: list[str] = []
        self._body_bytes = 0
        self._open_tags: list[str] = []
        self._img_count = 0
        self._budget_full = False

    def _emit_raw(self, text: str) -> bool:
        b = len(text.encode("utf-8"))
        if self._body_bytes + b > self.max_body_bytes:
            self._budget_full = True
            return False
        self._body_chunks.append(text)
        self._body_bytes += b
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if self._skip_depth > 0:
            if tl in _SKIP_TAGS:
                self._skip_depth += 1
            return
        if tl in _SKIP_TAGS:
            self._skip_depth = 1
            return
        if tl == "head":
            self._in_head = True
            return
        if tl == "body":
            self._in_head = False
            return
        if tl == "title":
            self._in_title = True
            return
        if self._budget_full or tl not in _ALLOWED_TAGS:
            return
        if tl == "img":
            if self._img_count >= self.MAX_IMAGES:
                return
            self._img_count += 1

        allowed = _ALLOWED_ATTRS.get(tl, set())
        attr_parts: list[str] = []
        seen_type = False
        for k, v in attrs:
            kl = k.lower()
            if kl not in allowed:
                continue
            val = v or ""
            if kl in ("href", "src", "action"):
                resolved = _sanitize_url_attr(val, self.base_url)
                if resolved is None:
                    if tl == "img":
                        self._img_count -= 1
                        return
                    if kl == "href":
                        resolved = "#"
                    else:
                        continue
                val = resolved
            if tl == "input" and kl == "type":
                seen_type = True
            attr_parts.append(f' {kl}="{html.escape(val, quote=True)}"')
        if tl == "input" and not seen_type:
            attr_parts.append(' type="text"')

        attr_str = "".join(attr_parts)
        if tl in _VOID_TAGS:
            self._emit_raw(f"<{tl}{attr_str} />")
        else:
            if self._emit_raw(f"<{tl}{attr_str}>"):
                self._open_tags.append(tl)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if tl in _VOID_TAGS:
            self.handle_starttag(tl, attrs)
        else:
            self.handle_starttag(tl, attrs)
            self.handle_endtag(tl)

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if self._skip_depth > 0:
            if tl in _SKIP_TAGS:
                self._skip_depth -= 1
            return
        if tl == "head":
            self._in_head = False
            return
        if tl == "title":
            self._in_title = False
            return
        if tl in _VOID_TAGS or tl not in self._open_tags:
            return
        while self._open_tags:
            top = self._open_tags.pop()
            self._body_chunks.append(f"</{top}>")
            self._body_bytes += len(top) + 3
            if top == tl:
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._in_head or self._budget_full:
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", data)
        if not collapsed:
            return
        escaped = html.escape(collapsed, quote=False)
        if not self._emit_raw(escaped):
            avail = self.max_body_bytes - self._body_bytes
            if avail > 16:
                prefix = collapsed[: max(0, avail // 3 - 4)]
                if prefix:
                    self._body_chunks.append(html.escape(prefix, quote=False))
                    self._body_bytes += len(prefix.encode("utf-8"))

    def finish(self) -> bytes:
        while self._open_tags:
            top = self._open_tags.pop()
            self._body_chunks.append(f"</{top}>")
        title_txt = html.escape("".join(self._title_parts).strip() or "Web", quote=False)[:120]
        doc = (
            f"{_XHTML_MP_HEADER}"
            f"<head><title>{title_txt}</title></head>\n"
            f"<body>{''.join(self._body_chunks)}</body>\n"
            f"</html>\n"
        )
        return doc.encode("utf-8", errors="replace")


def _transcode_html_if_needed(
    body: bytes,
    content_type: str,
    base_url: str = "",
    *,
    max_body_bytes: int = 40_000,
) -> tuple[bytes, str]:
    """Transcode HTML/XHTML documents to compact XHTML Mobile 1.0 with http:// links."""
    ct_low = content_type.lower()
    if "html" not in ct_low:
        if "wap.wml" in ct_low:
            return _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body), content_type
        return body, content_type
    low_body = body.lower()
    if (
        "vnd.wap.xhtml+xml" in ct_low
        and len(body) <= 32_768
        and b"<script" not in low_body
        and b"<svg" not in low_body
    ):
        return _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body), content_type
    text = _decode_html_bytes(body, content_type)
    parser = _FeaturePhoneHtmlTranscoder(base_url=base_url, max_body_bytes=max_body_bytes)
    try:
        parser.feed(text)
        parser.close()
        return parser.finish(), "application/vnd.wap.xhtml+xml; charset=utf-8"
    except Exception:
        rewritten = _RE_HTML_HTTPS_ATTR.sub(rb"\1http://", body)
        return rewritten, content_type


def _transcode_image(
    body: bytes,
    content_type: str,
    max_width: int = 220,
    max_height: int = 220,
    *,
    max_pixels: int = 16_000_000,
) -> tuple[bytes, str]:
    """Convert WebP/AVIF or oversized images into compact baseline JPEG for feature-phone browsers."""
    ct_low = content_type.lower()
    if not ct_low.startswith("image/"):
        return body, content_type
    try:
        with Image.open(io.BytesIO(body)) as im:
            pixels = im.width * im.height
            if max_pixels > 0 and pixels > max_pixels:
                raise ImageTooLargeError(
                    f"Image dimensions {im.width}x{im.height} ({pixels} px) exceed limit ({max_pixels} px)"
                )
            fmt = (im.format or "").upper()
            needs_convert = (
                fmt in ("WEBP", "AVIF")
                or "webp" in ct_low
                or "avif" in ct_low
                or len(body) > 32_768
                or im.width > max_width
                or im.height > max_height
            )
            if not needs_convert:
                return body, content_type
            if getattr(im, "is_animated", False):
                im.seek(0)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                out_im = bg
            else:
                out_im = im.convert("RGB")
            if out_im.width > max_width or out_im.height > max_height:
                out_im.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out_im.save(buf, format="JPEG", quality=70, progressive=False, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Image.DecompressionBombError as exc:
        raise ImageTooLargeError(f"Image exceeds Pillow decompression limit: {exc}") from exc
    except ImageTooLargeError:
        raise
    except Exception:
        return body, content_type
