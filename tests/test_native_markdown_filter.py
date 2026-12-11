import shutil
import subprocess
import unittest
from pathlib import Path

from wechat2dot.sync.formatted_reply import display_math, filter_blocks
from wechat2dot.sync.layout_blocks import layout_blocks
from wechat2dot.sync.markdown_filter import filter_markdown
from wechat2dot.sync.room import _MARKDOWN_LINKS

ORACLE = Path(__file__).resolve().parents[1] / "wechat_dot_bridge/codecs/markdown.mjs"


class WeChatMarkdown(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("node"), "Node is required for the upstream comparison"
    )
    def test_differential_against_tencent_codec(self):
        samples = [
            "",
            "\n",
            "!",
            "![",
            "![]",
            "![](",
            "![alt](target)",
            "x![](/a_(b))y",
            "![a]x*中*",
            "![]\n_next_",
            "![ a\nb](url)",
            "![a]\n(no)",
            "`",
            "``",
            "```",
            "```python\n*中文*\n```\n*中文*",
            "~~~\n_中_\n~~~",
            "`*中文*`",
            "> *颜*",
            "　*中文*",
            "* * * \n_h_",
            "------\n",
            "___",
            "_ _ _\r\n",
            " ___\n",
            "#### 七",
            "##### 五",
            "###### 六\nx",
            "####### 七",
            "#####\t五",
            "#######",
            "**字**",
            "__字__",
            "*中**文**a*",
            "一*ab\n二*",
            "a_x__y_",
            "*\n*结尾*",
            "***\n中\n***",
            "***x*",
            "_abc_ tail**",
            "末尾_",
            "## \r\n#### 帽\n",
            "X![a\n](*中*)Z",
            "~~线~~|表|",
            "a___\n## 测试\n___",
            "______*",
            "_**_",
        ]
        for marker in ("*", "_", "***", "___"):
            samples.extend(
                marker + body + marker
                for body in (
                    "汉字",
                    "字 abc",
                    "한국어",
                    "English words",
                    "éü",
                    "∑",
                    "😀",
                    "世界\n多行",
                    "v2.4",
                    "内**粗**文",
                    "a_b*c",
                    "©かな",
                )
            )
        self.assertGreaterEqual(len(samples), 60)
        for sample in samples:
            with self.subTest(sample=sample):
                result = subprocess.run(
                    ["node", str(ORACLE)],
                    input=sample.encode(),
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
                self.assertEqual(filter_markdown(sample).encode(), result.stdout)

    def test_layout_protects_literals_and_money_and_adapts_math(self):
        source = (
            "##### 数学\n\n*中文* + *English*，公式 $a_b + c$，价格 $5 和 $10。\n\n"
            "`$原样$ *不动*`\n\n> ~~~\n> $保持$ _保持_\n> ~~~\n\n"
            "$$\n\\frac{1}{2}\n\n+x\n$$\n\n$$a+b$$"
        )
        blocks = layout_blocks(display_math(source), render_links=lambda t: t)
        result = "".join(b.text for b in filter_blocks(blocks, _MARKDOWN_LINKS))
        self.assertEqual(
            result,
            (
                "数学\n\n中文 + *English*，公式 `a_b + c`，价格 $5 和 $10。\n\n"
                "`$原样$ *不动*`\n\n> ~~~\n> $保持$ _保持_\n> ~~~\n\n"
                "```\n\\frac{1}{2}\n\n+x\n```\n\n```\na+b\n```"
            ),
        )

    def test_source_images_respect_commonmark_and_cap(self):
        urls = []
        source = (
            "`![](https://img.test/skip)`\n\n![a][ref]\n\n[ref]: https://img.test/a\n\n"
            + "\n".join(f"![](https://img.test/{n})" for n in range(6))
        )
        layout_blocks(source, render_links=lambda t: t, image_urls=urls)
        self.assertEqual(urls, ["https://img.test/" + n for n in ("a", "0", "1", "2")])

    def test_chatgpt_math_delimiters_and_adjacent_currency(self):
        source = "预算$5，公式$x^2$，另有 \\(a+b\\)。\n\n\\[\\sum_i\n+x\\]\n\n$$5 + 1$$"
        blocks = layout_blocks(display_math(source), render_links=lambda t: t)
        rendered = "".join(b.text for b in filter_blocks(blocks, _MARKDOWN_LINKS))
        self.assertEqual(
            rendered,
            "预算$5，公式`x^2`，另有 `a+b`。\n\n```\n\\sum_i\n+x\n```\n\n```\n5 + 1\n```",
        )
