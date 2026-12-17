import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parent


class ChatContainerBilliardsDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chat_js = (ROOT / "static" / "chat.js").read_text(encoding="utf-8")
        cls.chat_html = (ROOT / "static" / "chat.html").read_text(encoding="utf-8")

    def test_transient_frame_allows_downloads_from_billiards(self):
        self.assertIn(
            "transientSubPageFrame.sandbox.toggle('allow-downloads', "
            "['/chat', '/album', '/theater', '/billiards'].includes(path)",
            self.chat_js,
        )

    def test_startup_frame_allows_downloads_from_billiards(self):
        self.assertIn(
            "['/chat', '/chatroom', '/album', '/theater', '/billiards'].includes(target.pathname)",
            self.chat_html,
        )


if __name__ == "__main__":
    unittest.main()
