#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["beautifulsoup4", "httpx"]
# ///
"""wx2md: 微信公众号文章 HTTP 抓包数据转 Markdown 工具。

从 Reqable 等抓包工具导出的 HTTP 原始响应中，提取微信公众号文章的元数据和正文，
转换为适配 Obsidian 的 Markdown 文档，并下载图片到本地。
"""

import re
import json
import logging
import html as html_module
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup, Tag, NavigableString

logger = logging.getLogger(__name__)

# 需要从 URL 中移除的隐私相关参数
SENSITIVE_PARAMS = {
    "key", "pass_ticket", "uin", "exportkey", "wap_sid2",
    "ascene", "devicetype", "version", "acctmode", "click_id",
    "wx_header", "fasttmpl_type", "fasttmpl_fullversion", "from_xworker",
    "xtrack", "subscene", "countrycode", "lang",
}

# 中文数字章节编号模式，用于识别标题
HEADING_NUMBER_PATTERN = re.compile(
    r"^[一二三四五六七八九十百千万]+、"
)


def sanitize_url(url: str) -> str:
    """移除 URL 中的隐私敏感参数。"""
    url = html_module.unescape(url)
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    cleaned = {k: v for k, v in params.items() if k not in SENSITIVE_PARAMS}
    new_query = urlencode(cleaned, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def make_short_url(biz: str, mid: str, idx: str, sn: str) -> str:
    """根据文章核心参数构造脱敏的短链接。"""
    return f"https://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx={idx}&sn={sn}#rd"


# ---------------------------------------------------------------------------
# 1. HTTP 响应解析
# ---------------------------------------------------------------------------

def parse_http_raw(raw_text: str) -> str:
    """从 HTTP 原始响应中分离出 HTML body（以首个空行为界）。"""
    separator = "\n\n"
    idx = raw_text.find(separator)
    if idx == -1:
        logger.warning("未找到 HTTP 头与 body 的空行分隔符，尝试整体作为 HTML 处理")
        return raw_text
    body = raw_text[idx + len(separator):]
    logger.info("HTTP 头部已剥离，body 长度: %d 字符", len(body))
    return body


# ---------------------------------------------------------------------------
# 2. 元数据提取
# ---------------------------------------------------------------------------

def _extract_js_var(html_text: str, var_name: str) -> str:
    """从 HTML 中提取 JavaScript 变量的值。"""
    # 匹配 var xxx = "value" 或 var xxx = 'value'
    patterns = [
        rf'var\s+{var_name}\s*=\s*["\']([^"\']*)["\']',
        rf'var\s+{var_name}\s*=\s*htmlDecode\(["\']([^"\']*?)["\']\)',
        rf"var\s+{var_name}\s*=\s*'([^']*?)'\.html\(false\)",
    ]
    for pattern in patterns:
        match = re.search(pattern, html_text)
        if match:
            return html_module.unescape(match.group(1))
    return ""


def extract_metadata(html_text: str) -> dict:
    """从 HTML 页面中提取文章元数据。"""
    title = _extract_js_var(html_text, "msg_title")
    nickname = _extract_js_var(html_text, "nickname")
    author = _extract_js_var(html_text, "author")
    ct = _extract_js_var(html_text, "ct")
    cover_url = _extract_js_var(html_text, "msg_cdn_url")

    # 提取 biz/mid/idx/sn 用于构造脱敏链接
    biz_match = re.search(r'__biz=([A-Za-z0-9=]+)', html_text)
    mid_match = re.search(r'"mid":\s*"(\d+)"', html_text) or re.search(r'mid=(\d+)', html_text)
    idx_val = _extract_js_var(html_text, "itemidx") or "1"
    sn_match = re.search(r'sn=([a-f0-9]+)', html_text)

    biz = biz_match.group(1) if biz_match else ""
    mid = mid_match.group(1) if mid_match else ""
    sn = sn_match.group(1) if sn_match else ""

    # 转换时间戳
    date_str = ""
    if ct and ct.isdigit():
        date_str = datetime.fromtimestamp(int(ct)).strftime("%Y-%m-%d")

    # 判断是否付费文章 (格式如 appmsg_needpay: '1' * 1)
    is_paid = bool(re.search(r"appmsg_needpay\s*[:=]\s*['\"]?1", html_text))

    short_url = make_short_url(biz, mid, idx_val, sn) if all([biz, mid, sn]) else ""

    metadata = {
        "title": title,
        "author": author or nickname,
        "source": nickname,
        "date": date_str,
        "cover_url": cover_url,
        "url": short_url,
        "is_paid": is_paid,
    }
    logger.info("元数据提取完成: title=%s, author=%s, date=%s", title, author, date_str)
    return metadata


# ---------------------------------------------------------------------------
# 3. 正文 HTML 提取
# ---------------------------------------------------------------------------

def extract_content_html(html_text: str) -> str:
    """提取 id='js_content' 内的正文 HTML。"""
    soup = BeautifulSoup(html_text, "html.parser")
    js_content = soup.find(id="js_content")
    if js_content:
        inner_html = js_content.decode_contents()
        logger.info("从 js_content 提取正文 HTML，长度: %d", len(inner_html))
        return inner_html

    # 回退：尝试 content_noencode
    match = re.search(r"content_noencode:\s*JsDecode\('(.+?)'\)", html_text)
    if match:
        raw = match.group(1)
        # 解码 \xNN 转义
        decoded = raw.encode("utf-8").decode("unicode_escape")
        logger.info("从 content_noencode 提取正文 HTML，长度: %d", len(decoded))
        return decoded

    logger.error("无法找到正文 HTML 内容")
    return ""


# ---------------------------------------------------------------------------
# 4. HTML -> Markdown 转换
# ---------------------------------------------------------------------------

class WxHtmlConverter:
    """微信文章 HTML 转 Markdown 转换器。"""

    def __init__(self, image_dir: str = "images") -> None:
        self.image_dir = image_dir
        self.image_urls: list[str] = []
        self._image_counter = 0

    def convert(self, content_html: str) -> str:
        """将正文 HTML 转换为 Markdown 文本。"""
        soup = BeautifulSoup(content_html, "html.parser")
        self._remove_ads(soup)
        lines = self._process_children(soup)
        md = "\n\n".join(line for line in lines if line is not None)
        # 清理多余空行
        md = re.sub(r"\n{3,}", "\n\n", md)
        return md.strip()

    def _remove_ads(self, soup: BeautifulSoup) -> None:
        """移除广告和不需要的自定义标签。"""
        for tag_name in ["mp-common-cpsad", "mp-style-type"]:
            for el in soup.find_all(tag_name):
                el.decompose()

    def _process_children(self, element: Tag) -> list[str]:
        """递归处理一个 HTML 元素的子节点，返回 Markdown 行列表。"""
        lines: list[str] = []
        for child in element.children:
            if isinstance(child, NavigableString):
                text = child.strip()
                if text:
                    lines.append(text)
            elif isinstance(child, Tag):
                result = self._process_tag(child)
                if result is not None:
                    if isinstance(result, list):
                        lines.extend(result)
                    else:
                        lines.append(result)
        return lines

    def _process_tag(self, tag: Tag) -> str | list[str] | None:
        """根据标签类型分发处理逻辑。"""
        name = tag.name

        if name == "p":
            return self._process_p(tag)
        elif name in ("ul", "ol"):
            return self._process_list(tag)
        elif name == "img":
            return self._process_img(tag)
        elif name == "a":
            return self._process_link(tag)
        elif name == "br":
            return None
        elif name == "blockquote":
            return self._process_blockquote(tag)
        elif name in ("section", "div", "span"):
            return self._process_container(tag)
        elif name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            # 微信"延伸阅读"区域常用 <h1> 包裹链接，不应生成 Markdown 标题
            inner_link = tag.find("a", href=True)
            if inner_link:
                return self._process_link(inner_link)
            text = tag.get_text(strip=True)
            return f"**{text}**" if text else None
        else:
            return self._process_container(tag)

    def _process_p(self, tag: Tag) -> str | None:
        """处理段落标签，识别加粗标题。"""
        # 检查是否只包含 <br>（空行占位）
        if tag.find("br") and not tag.get_text(strip=True):
            return None

        text = self._extract_inline_text(tag)
        if not text:
            return None

        # 判断是否为章节标题：整段加粗 + 中文编号开头
        if self._is_bold_paragraph(tag) and HEADING_NUMBER_PATTERN.match(text):
            return f"## {text}"

        # 判断是否为加粗小标题（如"延伸阅读："）
        if self._is_bold_paragraph(tag) and len(text) <= 30:
            return f"**{text}**"

        return text

    def _is_bold_paragraph(self, tag: Tag) -> bool:
        """判断段落是否整体加粗。"""
        # 查找含有 font-weight: bold 的 span
        for span in tag.find_all("span"):
            style = span.get("style", "")
            if "font-weight" in style and ("bold" in style or "700" in style):
                # 检查该 span 是否包含段落的全部文本
                span_text = span.get_text(strip=True)
                para_text = tag.get_text(strip=True)
                if span_text and span_text == para_text:
                    return True
        return False

    def _extract_inline_text(self, tag: Tag) -> str:
        """提取内联文本，处理嵌套 span/a/img 等。"""
        parts: list[str] = []
        for child in tag.descendants:
            if isinstance(child, NavigableString):
                parent = child.parent
                if parent and parent.name in ("script", "style"):
                    continue
                text = str(child).strip()
                if text:
                    parts.append(text)
            elif isinstance(child, Tag):
                if child.name == "img":
                    img_md = self._process_img(child)
                    if img_md:
                        parts.append(img_md)
                elif child.name == "a" and child.get("href"):
                    link_md = self._process_link(child)
                    if link_md:
                        parts.append(link_md)
                        # 跳过链接内部的文本（已处理）
                        for desc in child.descendants:
                            if isinstance(desc, NavigableString):
                                text = str(desc).strip()
                                if text and text in parts:
                                    pass  # 会被自然收集
        # 去重：链接文本可能重复收集
        return self._deduplicate_link_text(parts, tag)

    def _deduplicate_link_text(self, parts: list[str], tag: Tag) -> str:
        """去除因链接处理导致的文本重复。"""
        # 简单拼接，然后移除因 <a> 内部文本被双重收集的问题
        result_parts: list[str] = []
        skip_texts: set[str] = set()

        # 收集所有链接的显示文本
        for a_tag in tag.find_all("a"):
            link_text = a_tag.get_text(strip=True)
            if link_text:
                skip_texts.add(link_text)

        for part in parts:
            if part.startswith("[") and "](" in part:
                # 这是一个 Markdown 链接，直接保留
                result_parts.append(part)
            elif part in skip_texts:
                # 跳过，因为已经在链接中包含
                continue
            else:
                result_parts.append(part)

        return "".join(result_parts)

    def _process_list(self, tag: Tag) -> list[str]:
        """处理 ul/ol 列表，返回单个字符串以避免列表项间产生多余空行。"""
        is_ordered = tag.name == "ol"
        items: list[str] = []
        for i, li in enumerate(tag.find_all("li", recursive=False), 1):
            text = self._extract_inline_text(li)
            if text:
                prefix = f"{i}. " if is_ordered else "- "
                items.append(f"{prefix}{text}")
        if items:
            return ["\n".join(items)]
        return []

    def _process_img(self, tag: Tag) -> str | None:
        """处理图片标签，收集 URL 并返回 Markdown 图片引用。"""
        src = tag.get("data-src") or tag.get("src", "")
        if not src or "mmbiz.qpic.cn" not in src:
            return None

        self._image_counter += 1
        # 根据图片 URL 推断格式
        fmt = "png"
        fmt_match = re.search(r'wx_fmt=(\w+)', src)
        if fmt_match:
            fmt = fmt_match.group(1)

        filename = f"img_{self._image_counter:02d}.{fmt}"
        self.image_urls.append((src, filename))
        return f"![{filename}]({self.image_dir}/{filename})"

    def _process_link(self, tag: Tag) -> str | None:
        """处理链接标签。"""
        href = tag.get("href", "")
        text = tag.get("textvalue") or tag.get_text(strip=True)
        if not href or not text:
            return None

        href = sanitize_url(href)
        return f"[{text}]({href})"

    def _process_blockquote(self, tag: Tag) -> str | None:
        """处理引用块。"""
        text = tag.get_text(strip=True)
        if not text:
            return None
        lines = text.split("\n")
        return "\n".join(f"> {line.strip()}" for line in lines if line.strip())

    def _process_container(self, tag: Tag) -> str | list[str] | None:
        """处理 section/div/span 等容器标签，递归处理子节点。"""
        # 如果 section 内只含一个 img，直接处理
        img = tag.find("img", recursive=False)
        if img and tag.name == "section" and len(list(tag.children)) == 1:
            return self._process_img(img)

        children_result = self._process_children(tag)
        if not children_result:
            return None
        if len(children_result) == 1:
            return children_result[0]
        return children_result


# ---------------------------------------------------------------------------
# 5. Obsidian frontmatter 生成
# ---------------------------------------------------------------------------

def generate_frontmatter(metadata: dict) -> str:
    """生成 Obsidian 兼容的 YAML frontmatter。"""
    tags = ["微信公众号"]
    if metadata.get("is_paid"):
        tags.append("付费文章")

    lines = [
        "---",
        f'title: "{metadata["title"]}"',
        f'author: "{metadata["author"]}"',
        f'source: "{metadata["source"]}"',
        f'date: {metadata["date"]}',
        f'tags: [{", ".join(tags)}]',
    ]
    if metadata.get("url"):
        lines.append(f'url: "{metadata["url"]}"')
    if metadata.get("cover_url"):
        lines.append(f'cover: "{metadata["cover_url"]}"')
    lines.append("---")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 6. 图片下载
# ---------------------------------------------------------------------------

def download_images(
    image_list: list[tuple[str, str]],
    output_dir: Path,
) -> None:
    """下载图片到本地目录。"""
    if not image_list:
        logger.info("无图片需要下载")
        return

    output_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=30, follow_redirects=True) as client:
        for url, filename in image_list:
            filepath = output_dir / filename
            if filepath.exists():
                logger.info("图片已存在，跳过: %s", filename)
                continue
            try:
                url_clean = html_module.unescape(url)
                resp = client.get(url_clean)
                resp.raise_for_status()
                filepath.write_bytes(resp.content)
                logger.info("图片下载成功: %s (%d bytes)", filename, len(resp.content))
            except Exception as e:
                logger.warning("图片下载失败: %s -> %s", filename, e)


# ---------------------------------------------------------------------------
# 7. 主流程
# ---------------------------------------------------------------------------

def convert_file(input_path: str, output_dir: str = "output") -> Path:
    """主入口：读取抓包文件，转换为 Markdown 并保存。

    Args:
        input_path: HTTP 原始响应文件路径
        output_dir: 输出目录

    Returns:
        生成的 Markdown 文件路径
    """
    input_path = Path(input_path)
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    logger.info("读取输入文件: %s", input_path)
    raw_text = input_path.read_text(encoding="utf-8")

    # 1) 分离 HTTP 头和 HTML body
    html_text = parse_http_raw(raw_text)

    # 2) 提取元数据
    metadata = extract_metadata(html_text)

    # 3) 提取正文 HTML
    content_html = extract_content_html(html_text)
    if not content_html:
        raise ValueError("无法提取正文内容")

    # 4) HTML -> Markdown
    converter = WxHtmlConverter(image_dir="images")
    md_body = converter.convert(content_html)

    # 5) 生成 frontmatter
    frontmatter = generate_frontmatter(metadata)

    # 6) 组装最终 Markdown
    title_line = f"# {metadata['title']}" if metadata["title"] else ""
    md_parts = [frontmatter, title_line, md_body]
    final_md = "\n\n".join(part for part in md_parts if part)

    # 保存 Markdown
    safe_title = re.sub(r'[\\/:*?"<>|]', '_', metadata.get("title", "article"))
    md_file = output_path / f"{safe_title}.md"
    md_file.write_text(final_md, encoding="utf-8")
    logger.info("Markdown 已保存: %s", md_file)

    # 7) 下载图片
    if converter.image_urls:
        images_dir = output_path / "images"
        download_images(converter.image_urls, images_dir)

    return md_file


def main() -> None:
    """CLI 入口。"""
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    parser = argparse.ArgumentParser(
        description="wx2md: 微信公众号文章抓包数据转 Markdown"
    )
    parser.add_argument(
        "input",
        help="HTTP 原始响应文件路径（如 data/http_raw.txt）",
    )
    parser.add_argument(
        "-o", "--output",
        default="output",
        help="输出目录（默认: output）",
    )
    args = parser.parse_args()

    result = convert_file(args.input, args.output)
    print(f"\n转换完成: {result}")


if __name__ == "__main__":
    main()
