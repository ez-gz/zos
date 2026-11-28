"""Render app-owned HTML only inside the raw response sandbox."""

import base64
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import tinycss2
from bs4 import BeautifulSoup

from .model import MIME

STATIC = Path(__file__).with_name("static")
SDK = (STATIC / "sdk.js").read_text()
SANDBOX = "allow-scripts allow-forms allow-modals"
CDNS = "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com"
RAW_CSP = (
    f"sandbox {SANDBOX}; default-src 'none'; script-src 'unsafe-inline' {CDNS}; "
    f"style-src 'unsafe-inline' {CDNS}; img-src data: blob:; font-src data:; "
    "connect-src 'none'; worker-src 'none'; frame-src 'none'; object-src 'none'; "
    "form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
)
RAW_HEADERS = {
    "Content-Security-Policy": RAW_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def render_html(path, assets):
    # The sandbox has an opaque origin. Its subresource requests cannot rely on
    # the admin's Strict cookie. Resolve only files in this app's snapshot.
    page = BeautifulSoup(assets[path].decode(), "html5lib")
    budget = 32 * 1024 * 1024

    def resolve(base, url):
        parsed = urlsplit(url)
        if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
            return None
        target = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(parsed.path)))
        return target if target in assets else None

    def charge(n):
        nonlocal budget
        budget -= n
        if budget < 0:
            raise ValueError("Expanded page exceeds 32 MiB")

    def embedded(base, url):
        target = resolve(base, url)
        if not target:
            return url
        mime = MIME.get(Path(target).suffix.lower(), "")
        if not (mime.startswith("image/") or mime == "font/woff2"):
            return url
        charge(4 * ((len(assets[target]) + 2) // 3))
        return f"data:{mime};base64," + base64.b64encode(assets[target]).decode()

    def css_urls(tokens, base):
        for token in tokens:
            if token.type == "url":
                value = embedded(base, token.value)
                if value != token.value:
                    token.representation = 'url("' + value + '")'
            elif token.type == "function":
                if (
                    token.lower_name == "url"
                    and len(token.arguments) == 1
                    and token.arguments[0].type == "string"
                ):
                    arg = token.arguments[0]
                    value = embedded(base, arg.value)
                    if value != arg.value:
                        arg.representation = '"' + value + '"'
                else:
                    css_urls(token.arguments, base)
            elif hasattr(token, "content") and token.content is not None:
                css_urls(token.content, base)

    def css(text, base):
        charge(len(text))
        tokens = tinycss2.parse_component_value_list(text)
        css_urls(tokens, base)
        return tinycss2.serialize(tokens)

    deferred = []
    for tag in page.find_all("script", src=True):
        target = resolve(path, tag["src"])
        if not target or not target.lower().endswith(".js"):
            continue
        code = assets[target].decode()
        charge(len(code))
        del tag["src"]
        tag.string = re.sub(r"</script", r"<\\/script", code, flags=re.I)
        if tag.has_attr("defer"):
            deferred.append(tag.extract())
    for tag in deferred:
        page.body.append(tag)
    for tag in page.find_all("style"):
        if tag.string:
            tag.string = css(str(tag.string), path)
    for tag in page.find_all("link", href=True):
        target = resolve(path, tag["href"])
        if "stylesheet" in tag.get("rel", []) and target and target.lower().endswith(".css"):
            replacement = page.new_tag("style")
            if tag.has_attr("media"):
                replacement["media"] = tag["media"]
            replacement.string = css(assets[target].decode(), target)
            tag.replace_with(replacement)
        elif "icon" in tag.get("rel", []):
            tag["href"] = embedded(path, tag["href"])
    for tag in page.find_all("img", src=True):
        tag["src"] = embedded(path, tag["src"])
    for tag in page.find_all(style=True):
        tag["style"] = css(tag["style"], path)
    for tag in page.find_all("a", href=True):
        target = resolve(path, tag["href"])
        if target and target.lower().endswith(".html"):
            tag["data-zos-page"] = target
    script = page.new_tag("script")
    script.string = SDK
    page.head.insert(0, script)
    return str(page)
