"""AliExpress bot-wall redirects are not dead links. Real 404s still are."""

import importlib.util
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

_SPEC = importlib.util.spec_from_file_location(
    "check_links",
    Path(__file__).resolve().parents[2] / "scripts" / "check_links.py",
)
check_links = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_links)


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "status", None, None)


class TestBotWalledShops(unittest.TestCase):
    def test_a_redirect_from_aliexpress_is_skipped(self):
        url = "https://a.aliexpress.com/_c3c7goPp"
        with patch.object(
            check_links.urllib.request,
            "urlopen",
            side_effect=_http_error(url, 302),
        ):
            status, detail = check_links.check_url(url)
        self.assertEqual(status, check_links.SKIP)
        self.assertIn("302", detail)

    def test_a_subdomain_redirect_is_skipped_and_a_lookalike_is_dead(self):
        shop = "https://www.aliexpress.com/item/1"
        lookalike = "https://aliexpress.com.example/item/1"
        with patch.object(
            check_links.urllib.request,
            "urlopen",
            side_effect=_http_error(shop, 302),
        ):
            shop_status, _detail = check_links.check_url(shop)
        with patch.object(
            check_links.urllib.request,
            "urlopen",
            side_effect=_http_error(lookalike, 302),
        ):
            other_status, other_detail = check_links.check_url(lookalike)
        self.assertEqual(shop_status, check_links.SKIP)
        self.assertEqual(other_status, check_links.DEAD)
        self.assertEqual(other_detail, "HTTP 302")

    def test_a_404_is_dead_on_aliexpress_and_elsewhere(self):
        for url in (
            "https://a.aliexpress.com/missing",
            "https://example.com/missing",
        ):
            with patch.object(
                check_links.urllib.request,
                "urlopen",
                side_effect=_http_error(url, 404),
            ):
                status, detail = check_links.check_url(url)
            self.assertEqual(status, check_links.DEAD, url)
            self.assertEqual(detail, "HTTP 404")


class TestInstallerLinkInAPullRequest(unittest.TestCase):
    INSTALLER = "https://raw.githubusercontent.com/idoshr/baristaos/main/install.sh"

    def status_for(self, url):
        with patch.dict(check_links.os.environ, {"GITHUB_EVENT_NAME": "pull_request"}):
            with patch.object(
                check_links.urllib.request,
                "urlopen",
                side_effect=_http_error(url, 404),
            ):
                return check_links.check_url(url)[0]

    def test_only_the_exact_installer_url_is_skipped(self):
        self.assertEqual(self.status_for(self.INSTALLER), check_links.SKIP)
        self.assertEqual(self.status_for(self.INSTALLER + "/"), check_links.DEAD)
