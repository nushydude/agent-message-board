"""Same-origin packaged favicon on both actual service mounts."""

from html.parser import HTMLParser
from xml.etree import ElementTree

import httpx
import pytest
from test_board import make_board
from test_monitor import running


class HeadLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.icons = []
        self.policy = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "icon":
            self.icons.append(attrs)
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy":
            self.policy = attrs["content"]


@pytest.mark.parametrize("mount", ["/", "/monitor/"])
def test_favicon_service_mount_and_boundaries(tmp_path, mount):
    board = make_board(tmp_path)
    with running(board) as origin, httpx.Client(trust_env=False) as client:
        document = client.get(origin + mount)
        head = HeadLinks()
        head.feed(document.text)
        assert len(head.icons) == 1
        assert head.icons[0] == {
            "rel": "icon", "type": "image/svg+xml", "href": "./favicon.svg", "sizes": "any"
        }
        icon_url = origin + mount + "favicon.svg"
        icon = client.get(icon_url)
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")
        assert icon.headers["cache-control"] == "no-store"
        assert icon.headers["x-content-type-options"] == "nosniff"
        assert icon.headers["referrer-policy"] == "no-referrer"
        assert "access-control-allow-origin" not in icon.headers
        svg = ElementTree.fromstring(icon.content)
        assert svg.tag == "{http://www.w3.org/2000/svg}svg"
        assert svg.attrib["viewBox"] == "0 0 32 32"
        assert not any(el.tag.endswith(("script", "image", "foreignObject")) for el in svg.iter())
        for policy in (head.policy, document.headers["content-security-policy"]):
            directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
            assert directives["img-src"] == "'self'"
            for key in ("default-src", "base-uri", "form-action", "object-src"):
                assert directives[key] == "'none'"
            for key in ("script-src", "style-src", "connect-src"):
                assert directives[key] == "'self'"
        assert "frame-ancestors 'none'" in document.headers["content-security-policy"]
        for headers in (
            {"Host": "evil.example"}, {"Origin": "https://evil.example"},
            {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
        ):
            assert client.get(icon_url, headers=headers).status_code == 403
        assert client.get(icon_url, headers={"Origin": origin}).status_code == 200
        assert client.get(origin + "/api/monitor").status_code == 401


@pytest.mark.parametrize("mount", ["/", "/monitor/"])
def test_favicon_edge_actual_service(tmp_path, mount):
    playwright = pytest.importorskip("playwright.sync_api")
    with running(make_board(tmp_path)) as origin, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        violations = []
        page.add_init_script("""
            window.faviconViolations = [];
            document.addEventListener('securitypolicyviolation', event => {
                window.faviconViolations.push(event.violatedDirective);
            });
        """)
        page.on("pageerror", lambda error: violations.append(str(error)))
        with page.expect_response(origin + mount + "favicon.svg") as fetched:
            page.goto(origin + mount)
        assert fetched.value.status == 200
        assert fetched.value.headers["content-type"].startswith("image/svg+xml")
        assert page.locator('link[rel="icon"]').evaluate("el => el.href") == (
            origin + mount + "favicon.svg"
        )
        assert page.evaluate("window.faviconViolations") == []
        assert violations == []
        assert page.get_by_label("Owner access token").is_visible()
        browser.close()
