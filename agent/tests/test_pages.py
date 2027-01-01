from __future__ import annotations

import glob
import os
import re
import unittest

PAGES_DIRECTORY = os.path.join(os.path.dirname(__file__), "..", "pages")
BENCH_NGINX_TEMPLATE = os.path.join(
    os.path.dirname(__file__), "..", "templates", "bench", "nginx.conf.jinja2"
)
NGINX_TEMPLATE = os.path.join(os.path.dirname(__file__), "..", "templates", "nginx", "nginx.conf.jinja2")


def read_pages():
    for path in sorted(glob.glob(os.path.join(PAGES_DIRECTORY, "*.html"))):
        with open(path) as f:
            yield os.path.basename(path), f.read()


class TestPages(unittest.TestCase):
    """The error pages are served by nginx when the site is already broken."""

    def test_pages_are_self_contained(self):
        # an external font or stylesheet would hang on the very networks these pages appear on
        for name, html in read_pages():
            self.assertNotIn("<link", html, name)
            self.assertNotIn('src="http', html, name)

    def test_server_header_names_dokos_cloud(self):
        # @dokos: Press compares this name to recognise our own proxies
        with open(NGINX_TEMPLATE) as f:
            self.assertIn("more_set_headers 'Server: Dokos Cloud';", f.read())

    def test_visited_links_are_marked_but_never_the_button(self):
        # a bare a:visited outranks .button's own colour and repaints its white label purple
        for name, html in read_pages():
            self.assertIn("a:not(.button):visited", html, name)
            self.assertNotIn(".button:visited", html, name)

    def test_placeholder_dashboard_links_are_rewritten(self):
        # the link ships pointing at the dashboard root; only the script knows the site name
        for name, html in read_pages():
            if "dashboard-url" in html:
                self.assertIn("dashboard/sites/${window.location.hostname}", html, name)

    def test_iframed_pages_escape_the_frame(self):
        # nginx injects the 500 page as an iframe. A link with no target loads into
        # that frame, and every destination sends X-Frame-Options: SAMEORIGIN.
        escaping_targets = ('target="_blank"', 'target="_top"')
        with open(BENCH_NGINX_TEMPLATE) as f:
            template = f.read()

        for name, html in read_pages():
            if f'iframe src="/{name}"' not in template:
                continue
            for tag in re.findall(r"<a\b[^>]*>", html):
                if 'href="http' in tag:
                    escapes = any(target in tag for target in escaping_targets)
                    self.assertTrue(escapes, f"{name}: {tag}")

    def test_bench_name_placeholder_is_substituted_by_nginx(self):
        # an unsubstituted __BENCH_NAME__ ships a dead link to the site owner
        with open(BENCH_NGINX_TEMPLATE) as f:
            template = f.read()

        substituted = "sub_filter '__BENCH_NAME__' '{{ bench_name }}';"
        for name, html in read_pages():
            if "__BENCH_NAME__" not in html:
                continue
            page_locations = template.count(f"location = /{name} {{")
            self.assertTrue(page_locations, f"{name} is not served by the bench nginx config")
            self.assertEqual(template.count(substituted), page_locations, name)


# @dokos
class TestDokosPages(unittest.TestCase):
    """Dokos Cloud serves every page in French first, with the English text below."""

    def test_every_page_is_translated(self):
        for name, html in read_pages():
            with self.subTest(page=name):
                self.assertIn('<html lang="fr">', html)
                self.assertIn('class="en" lang="en"', html)
                self.assertIn("Hébergé par Dokos SAS", html)

    def test_no_page_links_to_frappe_cloud(self):
        for name, html in read_pages():
            with self.subTest(page=name):
                self.assertNotIn("frappecloud.com", html)

    def test_gateway_and_server_errors_are_translated(self):
        expected = {
            "bad_gateway.html": "Ce site ne répond pas",
            "gateway_timeout.html": "Ce site a mis trop de temps à répondre",
            "internal_server_error.html": "L'application a renvoyé une erreur",
        }
        pages = dict(read_pages())
        for name, title in expected.items():
            with self.subTest(page=name):
                self.assertIn(f"<h1>{title}</h1>", pages[name])
                self.assertIn("<title>Dokos Cloud</title>", pages[name])
