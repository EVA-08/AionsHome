import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent


class TavilySettingsUiTests(unittest.TestCase):
    def test_settings_page_exposes_and_saves_tavily_key(self):
        html = (ROOT / "static" / "settings.html").read_text(encoding="utf-8")

        self.assertIn('id="tavilyApiKeyInput"', html)
        self.assertIn("Tavily API Key", html)
        # The key is tracked as a dirty secret and only submitted when edited.
        self.assertIn('tavilyApiKeyInput: "tavily_api_key"', html)
        self.assertIn("markSecretDirty('tavilyApiKeyInput')", html)
        # Saved keys arrive masked and are shown as a placeholder hint.
        self.assertIn(
            'setSecretInputState("tavilyApiKeyInput", s.tavily_api_key_masked)', html
        )
        self.assertNotIn('tavily_api_key: $("tavilyApiKeyInput").value.trim()', html)
        self.assertNotIn('$("tavilyApiKeyInput").value = s.tavily_api_key', html)

    def test_personal_data_cleanup_mentions_tavily_key(self):
        cleanup_bat = (ROOT.parent / "清理个人数据.bat").read_text(encoding="utf-8")

        self.assertIn("Tavily", cleanup_bat)


if __name__ == "__main__":
    unittest.main()
