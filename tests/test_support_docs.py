import json
import unittest
from unittest.mock import MagicMock, patch

import support_ai.docs as docs


class OfficialDocumentationRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        with docs._DOC_CACHE_LOCK:
            docs._DOC_CACHE.clear()

    def test_only_allows_the_official_documentation_hosts(self) -> None:
        self.assertTrue(
            docs._is_official_docs_url(
                "https://docs.minecraftforge.net/en/latest/"
            )
        )
        self.assertTrue(
            docs._is_official_docs_url("https://docs.fabricmc.net/players/")
        )
        self.assertFalse(
            docs._is_official_docs_url("https://example.com/docs/")
        )
        self.assertFalse(
            docs._is_official_docs_url(
                "https://docs.fabricmc.net.example.com/players/"
            )
        )

    def test_fetch_cache_reuses_official_document_until_expiry(self) -> None:
        response = MagicMock()
        response.geturl.return_value = docs.FORGE_SEARCH_INDEX_URL
        response.read.return_value = b"official docs"
        response.headers.get_content_charset.return_value = "utf-8"
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response

        with patch(
            "support_ai.docs.urllib.request.build_opener",
            return_value=opener,
        ):
            first = docs._fetch_cached_text(docs.FORGE_SEARCH_INDEX_URL)
            second = docs._fetch_cached_text(docs.FORGE_SEARCH_INDEX_URL)

        self.assertEqual(first, "official docs")
        self.assertEqual(second, first)
        opener.open.assert_called_once()

    def test_forge_search_ranks_matching_sections_and_keeps_official_urls(self) -> None:
        index = {
            "docs": [
                {
                    "location": "gettingstarted/",
                    "title": "Getting Started",
                    "text": "Build a basic Forge mod.",
                },
                {
                    "location": "gettingstarted/#crash-report",
                    "title": "Crash Reports",
                    "text": "Read the crash report and locate the exception.",
                },
                {
                    "location": "blocks/",
                    "title": "Blocks",
                    "text": "Register blocks in the game.",
                },
            ]
        }

        with patch(
            "support_ai.docs._fetch_cached_text",
            return_value=json.dumps(index),
        ):
            results = docs._forge_passages("Forge crash report exception")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "Crash Reports")
        self.assertIn("docs.minecraftforge.net/en/latest/gettingstarted/#crash-report", results[0][1])
        self.assertIn("exception", results[0][2])

    def test_forge_search_does_not_return_weakly_related_pages(self) -> None:
        index = {
            "docs": [
                {
                    "location": "concepts/sides/",
                    "title": "Sides",
                    "text": "Crash reports mention an exception when a side is wrong.",
                },
            ]
        }

        with patch(
            "support_ai.docs._fetch_cached_text",
            return_value=json.dumps(index),
        ):
            results = docs._forge_passages("Forge crash report exception")

        self.assertEqual(results, [])

    def test_fabric_search_fetches_only_english_player_pages(self) -> None:
        page_url = "https://docs.fabricmc.net/players/troubleshooting/crash-reports"
        sitemap = (
            "<urlset>"
            f"<url><loc>{page_url}</loc></url>"
            "<url><loc>https://docs.fabricmc.net/uk_ua/players/faq</loc></url>"
            "<url><loc>https://docs.fabricmc.net/develop/mods</loc></url>"
            "<url><loc>https://example.com/players/crash</loc></url>"
            "</urlset>"
        )
        page = """
            <html><head><title>Crash Reports | Fabric Docs</title></head>
            <body><main class="main"><nav>Navigation noise</nav>
            <article><h1>Crash Reports</h1>
            <p>Find crash reports to diagnose Minecraft crashes.</p>
            </article></main></body></html>
        """

        def fake_fetch(url: str) -> str | None:
            if url == docs.FABRIC_SITEMAP_URL:
                return sitemap
            if url == page_url:
                return page
            return None

        with patch(
            "support_ai.docs._fetch_cached_text",
            side_effect=fake_fetch,
        ):
            results = docs._fabric_passages("Fabric crash report")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "Crash Reports")
        self.assertEqual(results[0][1], page_url)
        self.assertIn("diagnose Minecraft crashes", results[0][2])
        self.assertNotIn("Navigation noise", results[0][2])

    def test_retrieval_requires_a_loader_named_in_user_messages(self) -> None:
        with patch("support_ai.docs._forge_passages") as forge, patch(
            "support_ai.docs._fabric_passages"
        ) as fabric:
            result = docs.retrieve_official_docs(
                "My mod crashes",
                [{"role": "assistant", "content": "Try Fabric."}],
            )

        self.assertEqual(result, "")
        forge.assert_not_called()
        fabric.assert_not_called()

    def test_no_matching_pages_does_not_claim_documentation_was_reviewed(self) -> None:
        with patch("support_ai.docs._forge_passages", return_value=[]):
            result = docs.retrieve_official_docs(
                "Forge crashes",
                [{"role": "user", "content": "I use Forge"}],
            )

        self.assertIn("No matching live excerpts", result)
        self.assertIn("Do not claim the docs were reviewed", result)


if __name__ == "__main__":
    unittest.main()
