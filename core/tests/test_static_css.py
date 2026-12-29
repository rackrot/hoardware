import re

from django.conf import settings

CSS = settings.BASE_DIR / "theme" / "static" / "css" / "dist" / "styles.css"


def test_built_css_urls_resolve_to_files():
    urls = [u for _, u in re.findall(r"url\(\s*(['\"]?)(.*?)\1\s*\)", CSS.read_text())]
    files = [u for u in urls if not u.startswith("data:")]

    assert any(u.endswith(".woff2") for u in files), "the built CSS references no fonts"
    assert [u for u in files if not (CSS.parent / u).is_file()] == []
