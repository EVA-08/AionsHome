"""EPUB parsing regression for #95: stdlib ``html.parser``, no direct ``lxml``.

The parser must keep producing the same chapters, titles, paragraphs, images and
annotation segments that the ``lxml`` parser produced.  ``ebooklib`` itself still
depends on ``lxml`` transitively (removed in a later ticket), so this module
guards the reading code against using ``lxml`` directly rather than asserting
that the package is absent from the interpreter.

The EPUB is written with ``ebooklib`` and parsed through the public
:func:`book.parse_epub` seam.
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip("ebooklib")
pytest.importorskip("bs4")

from ebooklib import epub  # noqa: E402

import book  # noqa: E402

ROOT = Path(__file__).resolve().parent

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"regression-image"


def _lxml_references(path: Path) -> list[str]:
    """Direct ``lxml`` imports or the ``'lxml'`` BeautifulSoup parser name."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                alias.name
                for alias in node.names
                if alias.name == "lxml" or alias.name.startswith("lxml.")
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "lxml" or node.module.startswith("lxml."):
                found.append(node.module)
        elif isinstance(node, ast.Constant) and node.value == "lxml":
            found.append("parser name 'lxml'")
    return found


def _paragraph(index: int, repeats: int = 100) -> str:
    """A distinct paragraph long enough to force multi-segment annotation."""
    return f"第{index}段：" + "窗外的雪落了一整夜，" * repeats


def _write_epub(directory: Path) -> Path:
    """Write a two-chapter EPUB: chapter order, titles, text and one image."""
    book_obj = epub.EpubBook()
    book_obj.set_identifier("p5-t09-demo")
    book_obj.set_title("回声之书")
    book_obj.set_language("zh")
    book_obj.add_author("林间")

    chapter_one = epub.EpubHtml(
        title="第一章 雪夜", file_name="ch1.xhtml", lang="zh"
    )
    chapter_one.content = "".join(
        ["<h1>第一章 雪夜</h1>"]
        + [f"<p>{_paragraph(i)}</p>" for i in range(1, 8)]
    )

    chapter_two = epub.EpubHtml(
        title="第二章 灯火", file_name="ch2.xhtml", lang="zh"
    )
    chapter_two.content = (
        "<h1>第二章 灯火</h1>"
        f"<p>{'灯芯在风里晃了一下。' * 16}</p>"
        f"<p>{'门后传来轻轻的脚步声。' * 16}</p>"
        '<p><img src="images/pic.png" alt="插图" /></p>'
    )

    book_obj.add_item(chapter_one)
    book_obj.add_item(chapter_two)
    book_obj.add_item(
        epub.EpubImage(
            uid="pic",
            file_name="images/pic.png",
            media_type="image/png",
            content=PNG_BYTES,
        )
    )
    book_obj.toc = (chapter_one, chapter_two)
    book_obj.add_item(epub.EpubNcx())
    book_obj.add_item(epub.EpubNav())
    book_obj.spine = ["nav", chapter_one, chapter_two]

    epub_path = directory / "demo.epub"
    epub.write_epub(str(epub_path), book_obj)
    return epub_path


class EpubParserRegressionTests(unittest.TestCase):
    def test_reading_code_uses_no_direct_lxml(self):
        """Acceptance #95: no ``import lxml`` and no ``'lxml'`` parser name."""
        sel = ("book.py", "routes/book.py")
        references = {
            relative: _lxml_references(ROOT / relative) for relative in sel
        }
        self.assertEqual(
            {relative: found for relative, found in references.items() if found},
            {},
            "Reading code must use the stdlib html.parser, not lxml",
        )

    def test_parse_epub_keeps_chapter_title_paragraph_and_image_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub_path = _write_epub(Path(tmp))
            parsed = book.parse_epub(str(epub_path))

        try:
            self.assertEqual(parsed.title, "回声之书")
            self.assertEqual(parsed.author, "林间")
            self.assertEqual([chapter.index for chapter in parsed.chapters], [0, 1])
            self.assertEqual(
                [chapter.title for chapter in parsed.chapters],
                ["第一章 雪夜", "第二章 灯火"],
            )

            first, second = parsed.chapters

            # Titles are emitted as the leading paragraph, then the body text.
            self.assertEqual(first.paragraphs[0], "第一章 雪夜")
            self.assertEqual(
                first.paragraphs[1:],
                [_paragraph(i) for i in range(1, 8)],
            )
            self.assertEqual(first.text_content, "\n".join(first.paragraphs))
            self.assertEqual(first.char_count, len(first.text_content))
            self.assertTrue(first.html_content.startswith('<p data-p="0">第一章 雪夜</p>'))

            # The image is saved under the book's image directory and rewritten
            # to the HTTP route; it never leaks into the plain-text paragraphs.
            image_path = book.BOOKS_DIR / parsed.book_id / "images" / "pic.png"
            self.assertEqual(image_path.read_bytes(), PNG_BYTES)
            image_url = f"/api/books/{parsed.book_id}/images/pic.png"
            self.assertIn(f'<img src="{image_url}" alt="插图"', second.html_content)
            self.assertIn('class="book-img"', second.html_content)
            self.assertNotIn(image_url, second.text_content)
            self.assertEqual(second.paragraphs[0], "第二章 灯火")

            # Annotation text splits on natural paragraph boundaries: every
            # paragraph is covered once, no batch exceeds the soft cap, and the
            # prompt text carries the original P numbering.
            segments = first.segments_meta
            self.assertGreaterEqual(len(segments), 2)
            self.assertEqual(
                [i for segment in segments for i in range(segment["start_p"], segment["end_p"] + 1)],
                list(range(len(first.paragraphs))),
            )
            self.assertTrue(
                all(segment["char_count"] <= book.SEGMENT_MAX_CHARS for segment in segments)
            )
            for segment in segments:
                annotate_text = book.build_annotate_text(
                    first.paragraphs,
                    segment["start_p"],
                    segment["end_p"],
                    segment,
                )
                self.assertTrue(annotate_text.startswith(f"【P{segment['start_p']}】"))
                self.assertIn(f"【P{segment['end_p']}】", annotate_text)
        finally:
            book.delete_book_files(parsed.book_id)


if __name__ == "__main__":
    unittest.main()
