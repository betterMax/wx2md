---
name: wx2md
description: 将微信公众号文章的 HTTP 抓包数据转换为 Obsidian 兼容的 Markdown 文件。当用户提到微信文章转 Markdown、公众号文章本地化、抓包数据解析、或提供了微信文章的 HTTP 原始响应文件时使用。
---

# wx2md - 微信公众号文章转 Markdown

## 快速使用

```bash
uv run wx2md.py <http_raw.txt> [-o output_dir]
```

输入：Reqable 等抓包工具导出的 HTTP 原始响应文本文件（含响应头 + HTML body）。

输出：
- `output/<文章标题>.md` — 含 Obsidian YAML frontmatter
- `output/images/img_01.png` ... — 文章内图片

## 输入文件要求

文件必须是完整的 HTTP 响应，包含：
1. HTTP 响应头（`HTTP/2 200` 开头，含 `Content-Type: text/html`）
2. 空行分隔符
3. HTML 响应体

获取方式：在 Reqable 中捕获微信 PC 客户端对 `mp.weixin.qq.com/s` 的 GET 请求，导出响应原始数据。

**付费文章必须在已付费状态下抓包**，否则只能获取预览内容。

## 故障排除

| 问题 | 原因 | 解决 |
|------|------|------|
| 输出内容不完整 | 付费文章未付费就抓包 | 付费后重新抓包 |
| 无法提取正文 | 文件不含 `js_content` div | 确认导出的是 HTML 响应而非 API JSON |
| 图片下载失败 | CDN 链接过期或网络问题 | 重新抓包获取新链接，或手动下载 |
| 编码乱码 | 文件非 UTF-8 编码 | 用 UTF-8 重新保存 |

## 技术要点

- 正文从 `id="js_content"` div 提取
- 元数据从 JS 变量区提取：`msg_title`、`nickname`、`ct`（时间戳）、`msg_cdn_url`
- 微信不使用 `<h2>` 标签，标题通过 `font-weight: bold` + 中文编号模式识别
- 图片使用 `data-src` 属性（懒加载），CDN 域名 `mmbiz.qpic.cn`
- URL 自动脱敏：移除 `key`、`pass_ticket`、`uin` 等隐私参数
