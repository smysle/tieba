#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import base64
import os
import sys
import time
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import render  # noqa: E402


class MarkdownTest(unittest.TestCase):
    def test_basic_blocks(self):
        html = render.markdown_to_html(
            "# 标题\n\n正文 **加粗** 和 `代码`\n\n- 一\n- 二\n\n> 引用\n\n---\n")
        self.assertIn("<h1>标题</h1>", html)
        self.assertIn("<strong>加粗</strong>", html)
        self.assertIn("<code>代码</code>", html)
        self.assertIn("<ul>", html)
        self.assertIn("<blockquote>", html)
        self.assertIn("<hr>", html)

    def test_table(self):
        html = render.markdown_to_html("| 时间 | 现场 |\n| --- | --- |\n| 11-02 | 开楼 |")
        self.assertIn("<table>", html)
        self.assertIn("<th>时间</th>", html)
        self.assertIn("<td>开楼</td>", html)

    def test_escapes_html(self):
        html = render.markdown_to_html("<script>alert(1)</script>")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_ordered_list(self):
        html = render.markdown_to_html("1. 第一\n2. 第二")
        self.assertIn("<ol>", html)
        self.assertIn("<li>第一</li>", html)

    def test_link_attribute_injection_xss_blocked(self):
        for payload in (
            '[x](https://a"autofocus=""onfocus="alert(1))',
            '[x](https://a"autofocus=""onfocus="x)',
            "[x](javascript:alert(1))",
            "[x](https://a'onclick='alert(1))",
            "![img](https://a\"onerror=\"x)",
        ):
            out = render.markdown_to_html(payload)
            self.assertNotIn("<a ", out, payload)
            self.assertNotIn("<img", out, payload)
            self.assertNotIn('onfocus="', out, payload)
            self.assertNotIn('onerror="', out, payload)
            self.assertNotIn("onclick='", out, payload)

        good = render.markdown_to_html("[贴吧](https://tieba.baidu.com/p/123?a=1&b=2)")
        self.assertIn('href="https://tieba.baidu.com/p/123?a=1&amp;b=2"', good)
        self.assertIn('rel="noopener noreferrer"', good)

    def test_url_underscores_and_code_spans_protected(self):
        out = render.markdown_to_html(
            "看 [链接](https://example.com/a_b_c*d*) 和 `**不加粗** _不斜体_ <tag>` 与 _页脚斜体_"
        )
        self.assertIn('href="https://example.com/a_b_c*d*"', out)
        self.assertIn("<code>**不加粗** _不斜体_ &lt;tag&gt;</code>", out)
        self.assertIn("<em>页脚斜体</em>", out)
        # 词中下划线不误转斜体
        intra = render.markdown_to_html("foo_bar_baz")
        self.assertNotIn("<em>", intra)

    def test_blockquote_depth_cap(self):
        deep = ">" * 1000 + " 深层引用"
        out = render.markdown_to_html(deep)
        self.assertIn("深层引用", out)
        self.assertLessEqual(out.count("<blockquote>"), 10)

    def test_redos_inputs_fast(self):
        t0 = time.monotonic()
        render.markdown_to_html("| a |\n" + "|" * 15000 + "a\n")
        render.markdown_to_html("[" * 15000)
        render.markdown_to_html("[a](" * 5000)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5, "ReDoS input took too long: %.3fs" % elapsed)

    def test_underscore_hr_breaks_paragraph(self):
        out = render.markdown_to_html("段落一\n___\n段落二")
        self.assertIn("<hr>", out)
        self.assertIn("<p>段落一</p>", out)
        self.assertIn("<p>段落二</p>", out)


class ReportPageTest(unittest.TestCase):
    def _sample_report(self, **overrides):
        base = {
            "id": "abc123",
            "tid": 42,
            "title": "吃瓜日报 · 测试",
            "mode": "daily",
            "provider": "local",
            "created_at": 1793500000,
            "markdown": "## 一句话吃瓜\n楼主在直播面基。\n\n> 引用\n\n_底部斜体_",
            "meta": {
                "floors": 12,
                "participants": 9,
                "span": 3600,
                "mode_name": "吃瓜日报",
                "engine": "本地规则",
                "thread_title": "面基翻车",
                "forum": "憨批",
            },
        }
        base.update(overrides)
        return base

    def test_page_contains_cover_and_body(self):
        page = render.report_page(self._sample_report(), {"tid": 42})
        self.assertIn("吃瓜日报 · 测试", page)
        self.assertIn("保存长图", page)
        self.assertIn("data:image/svg+xml;base64,", page)
        self.assertIn("<h2>一句话吃瓜</h2>", page)
        self.assertIn("<em>底部斜体</em>", page)
        self.assertIn("12 楼", page)

    def test_local_cover_uses_report_mode_and_wraps_long_titles(self):
        title = "周末街拍集合帖 · 沿江步道和老车站怎么选？" + "附详细路线" * 8
        for name in ("中立日报", "中立结构化报告", "热点复盘", "极简速吃"):
            with self.subTest(name=name):
                report = self._sample_report()
                report["meta"].update(mode_name=name, thread_title=title)
                page = render.report_page(report)
                encoded = page.split("data:image/svg+xml;base64,", 1)[1].split('"', 1)[0]
                cover = ET.fromstring(base64.b64decode(encoded))
                self.assertIn(name, list(cover.itertext()))
                self.assertNotIn("吃瓜日报", list(cover.itertext()))
                lines = [node.text for node in cover.iter("{http://www.w3.org/2000/svg}tspan")]
                self.assertEqual(len(lines), 2)
                self.assertTrue(all(len(line) <= 17 for line in lines))
                self.assertTrue(lines[-1].endswith("…"))
                self.assertIn("<h1>" + title + "</h1>", page)
                self.assertNotRegex(page, r"第 \d+ 期")

    def test_csp_nonce_no_inline_onclick_and_clipboard_bridge(self):
        page = render.report_page(self._sample_report(), {"tid": 42}, nonce="testNonce123")
        self.assertNotIn("onclick=", page)
        self.assertIn('id="btn-save-img"', page)
        self.assertIn('id="btn-copy-md"', page)
        self.assertIn('id="btn-print"', page)
        self.assertIn('<script nonce="testNonce123">', page)
        self.assertIn("guatan-copy-md", page)
        self.assertIn("postMessage", page)
        self.assertIn("execCommand", page)
        self.assertIn("#fdfaf8", page)
        self.assertIn("14000", page)

        page_no_nonce = render.report_page(self._sample_report(), {"tid": 42})
        self.assertIn("<script>", page_no_nonce)
        self.assertNotIn("<script nonce=", page_no_nonce)

    def test_cover_url_and_src_url_xss_blocked(self):
        bad_report = self._sample_report(tid='42" onclick="alert(1)')
        page = render.report_page(
            bad_report,
            cover_url='https://evil.com/a.png" onerror="alert(1)',
        )
        self.assertNotIn('onerror="alert(1)', page)
        self.assertNotIn('onclick="alert(1)', page)
        # 恶意 cover_url 回退到本地 SVG data URI
        self.assertIn("data:image/svg+xml;base64,", page)

        page_js = render.report_page(self._sample_report(), cover_url="javascript:alert(1)")
        self.assertNotIn("javascript:alert(1)", page_js)
        self.assertIn("data:image/svg+xml;base64,", page_js)

        page_ok = render.report_page(self._sample_report(), cover_url="/covers/abc.png")
        self.assertIn('src="/covers/abc.png"', page_ok)
        self.assertIn('rel="noopener noreferrer"', page_ok)

    def test_cover_svg_is_valid_and_escapes_date_and_ctrl_chars(self):
        svg = render.cover_svg(
            "测试\x00标题\x07",
            "憨批\x0b · 12 楼",
            "</text><script>alert(1)</script>\x08",
            2,
        )
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("吃瓜日报", svg)
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;/text&gt;&lt;script&gt;", svg)
        self.assertNotIn("\x00", svg)
        self.assertNotIn("\x07", svg)
        self.assertNotIn("\x08", svg)
        self.assertNotIn("\x0b", svg)
        self.assertLess(len(svg), 12000)


if __name__ == "__main__":
    unittest.main()
