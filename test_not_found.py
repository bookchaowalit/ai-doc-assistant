"""Unknown pages: browsers get the HTML 404 page, API clients keep the JSON error body."""

import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

with (
    patch("dotenv.load_dotenv"),
    patch.dict(
        os.environ,
        {
            "OPENAI_API_KEY": "",
            "ANONYMIZED_TELEMETRY": "False",
        },
    ),
):
    import main


class NotFoundTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_browser_gets_html_404_page(self):
        response = self.client.get("/no-such-page/", headers={"Accept": "text/html,application/xhtml+xml"})
        self.assertEqual(response.status_code, 404)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("<html lang=", response.text)

    def test_api_client_keeps_json_404(self):
        response = self.client.get("/no-such-page/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Not Found"})


if __name__ == "__main__":
    unittest.main()
