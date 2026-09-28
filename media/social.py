"""Links de publicações e fotos públicas; perfis e prévias não são mídia."""
import asyncio
import html
import json
import logging
import re
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
_DOMAINS = {
    "instagram": ("instagram.com",),
    "x": ("x.com", "twitter.com"),
    "facebook": ("facebook.com", "fb.watch"),
    "tiktok": ("tiktok.com",),
    "kwai": ("kwai.com",),
}


def platform(url):
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or p.username or p.password or p.port not in (None, 80, 443):
            return None
        host = (p.hostname or "").lower()
        return next((name for name, domains in _DOMAINS.items()
                     if any(host == d or host.endswith("." + d) for d in domains)), None)
    except ValueError:
        return None


def post_kind(url):
    """Reconhece caminhos de publicação, incluindo links de compartilhamento."""
    site = platform(url)
    p = urlparse(url) if site else None
    if p is None:
        return None
    path = p.path.rstrip("/")
    params = parse_qs(p.query)
    if site == "instagram":
        if re.fullmatch(r"/p/[\w-]+", path):
            return "post"
        if re.fullmatch(r"/(?:reel|reels|tv)/[\w-]+", path):
            return "video"
        if re.fullmatch(r"/share/[\w-]+", path):
            return "short"
    elif site == "x":
        if re.fullmatch(r"/(?:[\w]+|i/web)/status/\d+(?:/(?:photo|video)/\d+)?", path):
            return "post"
    elif site == "facebook":
        if p.hostname.lower().endswith("fb.watch") and re.fullmatch(r"/[\w-]+", path):
            return "short"
        if re.fullmatch(r"/share/(?:[pvr]/)?[\w-]+", path):
            return "short"
        if path in ("/photo", "/photo.php") and any(v.isdigit() for v in params.get("fbid", [])):
            return "photo"
        if re.fullmatch(r"/[^/]+/photos/(?:[^/]+/)*\d+", path):
            return "photo"
        if re.fullmatch(r"/(?:[^/]+/videos|reel)/[\w-]+", path):
            return "video"
        if path in ("/watch", "/video.php") and any(v.isdigit() for v in params.get("v", [])):
            return "video"
        if (re.fullmatch(r"/(?:[^/]+|groups/[^/]+)/posts/[\w-]+", path)
                or path in ("/story.php", "/permalink.php") and params.get("story_fbid")):
            return "post"
    elif site == "tiktok":
        if re.fullmatch(r"/@[^/]+/(?:video|photo)/\d+", path):
            return "post"
        if (p.hostname.lower() in ("vm.tiktok.com", "vt.tiktok.com") and path
                or re.fullmatch(r"/t/[\w-]+", path)):
            return "short"
    elif site == "kwai":
        if re.fullmatch(r"/(?:p|photo|video)/[\w-]+", path):
            return "post"
        if re.fullmatch(r"/s/[\w-]+", path):
            return "short"
    return None


async def resolve_post_url(url):
    """Resolve encurtadores sem seguir redirecionamentos para sites externos."""
    if post_kind(url) != "short":
        return url if post_kind(url) else None
    original_site = platform(url)
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": UA}) as client:
            for _ in range(5):
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        target = urljoin(url, response.headers.get("location", ""))
                        if platform(target) != original_site:
                            return None
                        url = target
                        continue
                    response.raise_for_status()
                    # Alguns encurtadores são tratados diretamente pelo yt-dlp.
                    return url if post_kind(url) else None
    except httpx.HTTPError:
        logger.warning("Não foi possível resolver link de %s", original_site)
    return None


def _image_url(value, site):
    if not isinstance(value, str):
        return ""
    value = html.unescape(value).replace("\\/", "/").replace("\\u0026", "&")
    try:
        p = urlparse(value)
        host = (p.hostname or "").lower()
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443):
            return ""
        if site == "x":
            return value if host == "pbs.twimg.com" and p.path.startswith("/media/") else ""
        if any(host == d or host.endswith("." + d) for d in ("cdninstagram.com", "fbcdn.net")):
            return value
    except ValueError:
        pass
    return ""


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _json_roots(soup):
    for script in soup.find_all("script"):
        text = script.string or script.get_text()
        try:
            yield json.loads(text)
            continue
        except (ValueError, TypeError):
            pass
        # O embed antigo atribui o JSON a window.__additionalDataLoaded(...).
        for match in re.finditer(r'[\{]', text or ""):
            try:
                root, _ = json.JSONDecoder().raw_decode(text[match.start():])
                yield root
                break
            except ValueError:
                continue


def parse_post_images(page, url, limit=10):
    site, kind = platform(url), post_kind(url)
    if site not in ("instagram", "facebook", "x") or kind not in ("post", "photo"):
        return []
    soup = BeautifulSoup(page, "html.parser")
    urls = []

    def add(value):
        value = _image_url(value, site)
        if value and value not in urls:
            urls.append(value)

    if site == "instagram":
        code = urlparse(url).path.strip("/").split("/")[-1]
        for root in _json_roots(soup):
            for node in _walk(root):
                if (node.get("shortcode") or node.get("code")) != code:
                    continue
                children = (node.get("edge_sidecar_to_children") or {}).get("edges") or []
                items = ([e.get("node", {}) for e in children] if children
                         else node.get("carousel_media") or [node])
                for item in items:
                    if (item.get("is_video") or item.get("media_type") == 2
                            or item.get("__typename") in ("GraphVideo", "XDTGraphVideo")):
                        continue
                    add(item.get("display_url"))
                    if not item.get("display_url"):
                        candidates = (item.get("image_versions2") or {}).get("candidates") or []
                        if candidates:
                            best = max(candidates, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))
                            add(best.get("url"))
        if not urls:
            for img in soup.select("img.EmbeddedMediaImage"):
                add(img.get("src"))
    elif site == "facebook":
        requested = (parse_qs(urlparse(url).query).get("fbid") or
                     [urlparse(url).path.rstrip("/").split("/")[-1]])[0]
        for root in _json_roots(soup):
            for node in _walk(root):
                # Fotos dentro de anexos, não avatars ou miniaturas de links.
                attachments = node.get("attachments") or node.get("all_subattachments")
                if attachments:
                    for item in _walk(attachments):
                        if item.get("__typename") == "Photo":
                            add((item.get("image") or {}).get("uri"))
                if node.get("__typename") == "Photo" and str(node.get("id")) == requested:
                    add((node.get("image") or {}).get("uri"))
    # OG sozinho só é suficiente para URL explícita de foto do Facebook ou
    # mídia hospedada em /media/ do X; nunca para perfil, card ou reel.
    if site == "x" or site == "facebook" and kind == "photo" and not urls:
        for tag in soup.select('meta[property="og:image"], meta[name="twitter:image"]'):
            add(tag.get("content"))
    return urls[:limit]


async def _x_images(client, url, limit):
    tid = re.search(r"/status/(\d+)", url).group(1)
    for api in ("https://api.fxtwitter.com", "https://api.vxtwitter.com"):
        try:
            response = await client.get(f"{api}/i/status/{tid}")
            response.raise_for_status()
            data = response.json()
            tweet = data.get("tweet") or data
            photos = (tweet.get("media") or {}).get("photos") or []
            photos += [m for m in tweet.get("media_extended", []) if m.get("type") == "image"]
            urls = list(dict.fromkeys(u for photo in photos
                                     if (u := _image_url(photo.get("url"), "x"))))
            if urls:
                return urls[:limit]
            if str(tweet.get("id") or tweet.get("tweetID")) == tid:
                return []  # Post sem fotos: não tenta baixar a prévia do link.
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            continue
    return None


async def fetch_post_images(url, limit=10):
    site = platform(url)
    if site not in ("instagram", "facebook", "x") or post_kind(url) not in ("post", "photo"):
        return []
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True,
                                     headers={"User-Agent": UA}) as client:
            if site == "x":
                photos = await _x_images(client, url, limit)
                if photos is not None:
                    return photos
            targets = [url]
            if site == "instagram":
                code = urlparse(url).path.strip("/").split("/")[-1]
                targets.insert(0, f"https://www.instagram.com/p/{code}/embed/")
            for target in targets:
                response = await client.get(target)
                if response.status_code == 200 and platform(str(response.url)) == site:
                    photos = await asyncio.to_thread(parse_post_images, response.text, url, limit)
                    if photos:
                        return photos
    except (httpx.HTTPError, ValueError, TypeError):
        logger.warning("Falha ao consultar fotos públicas de %s", site, exc_info=True)
    return []
