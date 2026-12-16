"""Links de publicações e fotos públicas; perfis e prévias não são mídia."""
import asyncio
import html
import json
import logging
import os
import random
import re
import string
from contextlib import AsyncExitStack
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
try:
    from curl_cffi.requests import AsyncSession as BrowserSession
except ImportError:
    BrowserSession = None

logger = logging.getLogger(__name__)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


@dataclass(frozen=True)


class PostMedia:
    kind: str
    url: str
    author: str = ''


class PostAccessError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _author_name(value):
    return ' '.join(html.unescape(value).split())[:80] if isinstance(value, str) else ''


def _cdn_url(value, domains):
    if not isinstance(value, str):
        return ""
    value = html.unescape(value).replace("\\/", "/").replace("\\u0026", "&")
    try:
        p = urlparse(value)
        host = (p.hostname or "").lower()
        if (p.scheme == "https" and not p.username and not p.password
                and p.port in (None, 443)
                and any(host == d or host.endswith("." + d) for d in domains)):
            return value
    except ValueError:
        pass
    return ""


def media_url(value, site, kind):
    """Aceita apenas os CDNs de mídia da plataforma, inclusive após redirects."""
    if site == "x":
        if kind == "video":
            return _cdn_url(value, ("video.twimg.com",))
        result = _cdn_url(value, ("pbs.twimg.com",))
        return result if urlparse(result).path.startswith("/media/") else ""
    if site in ("instagram", "facebook"):
        return _cdn_url(value, ("cdninstagram.com", "fbcdn.net"))
    if site == "threads":
        return _cdn_url(value, ("cdninstagram.com", "fbcdn.net"))
    if site == "tiktok":
        return _cdn_url(value, ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
                                "byteoversea.com", "ibytedtos.com", "ibyteimg.com",
                                "muscdn.com", "tikwm.com"))
    return ""
_DOMAINS = {
    "instagram": ("instagram.com",),
    "x": ("x.com", "twitter.com"),
    "facebook": ("facebook.com", "fb.watch"),
    "tiktok": ("tiktok.com",),
    "kwai": ("kwai.com",),
    "youtube": ("youtube.com",),
    "bluesky": ("bsky.app",),
    "reddit": ("reddit.com", "v.redd.it"),
    "threads": ("threads.com", "threads.net"),
}


def platform(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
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
        if re.fullmatch(r"/p/[\w-]{1,64}", path):
            return "post"
        if re.fullmatch(r"/(?:reel|reels|tv)/[\w-]{1,64}", path):
            return "video"
        if re.fullmatch(r"/share/[\w-]{1,64}", path):
            return "short"
    elif site == "x":
        if re.fullmatch(r"/(?:[\w]{1,32}|i/web)/status/\d{1,25}(?:/(?:photo|video)/\d{1,3})?", path):
            return "post"
    elif site == "facebook":
        if p.hostname.lower().endswith("fb.watch") and re.fullmatch(r"/[\w-]{1,64}", path):
            return "short"
        if re.fullmatch(r"/share/(?:[pvr]/)?[\w-]{1,64}", path):
            return "short"
        if path in ("/photo", "/photo.php") and any(v.isdigit() and len(v) <= 25 for v in params.get("fbid", [])):
            return "photo"
        if re.fullmatch(r"/[^/]{1,64}/photos/(?:[^/]{1,64}/)*\d{1,25}", path):
            return "photo"
        if re.fullmatch(r"/(?:[^/]{1,64}/videos|reel)/[\w-]{1,64}", path):
            return "video"
        if path in ("/watch", "/video.php") and any(v.isdigit() and len(v) <= 25 for v in params.get("v", [])):
            return "video"
        if (re.fullmatch(r"/(?:[^/]{1,64}|groups/[^/]{1,64})/posts/[\w-]{1,64}", path)
                or path in ("/story.php", "/permalink.php")
                and any(v.isdigit() and len(v) <= 25 for v in params.get("story_fbid", []))):
            return "post"
    elif site == "tiktok":
        if re.fullmatch(r"/@[^/]{1,64}/(?:video|photo)/\d{1,25}", path):
            return "post"
        if (p.hostname.lower() in ("vm.tiktok.com", "vt.tiktok.com") and re.fullmatch(r"/[\w-]{1,64}", path)
                or re.fullmatch(r"/t/[\w-]{1,64}", path)):
            return "short"
    elif site == "kwai":
        if re.fullmatch(r"/(?:p|photo|video)/[\w-]{1,64}", path):
            return "post"
        if re.fullmatch(r"/s/[\w-]{1,64}", path):
            return "short"
    elif site == "youtube":
        if re.fullmatch(r"/shorts/[\w-]{1,64}", path):
            return "video"
    elif site == "bluesky":
        if re.fullmatch(r"/profile/[^/]{1,128}/post/[\w-]{1,64}", path):
            return "post"
    elif site == "reddit":
        if p.hostname.lower() == "v.redd.it" and re.fullmatch(r"/[\w-]{1,64}", path):
            return "video"
        if re.fullmatch(r"/(?:r/[^/]{1,64}/)?comments/[\w-]{1,64}(?:/[^/]{1,128})?", path):
            return "post"
    elif site == "threads":
        if re.fullmatch(r"/@[^/]{1,64}/post/[\w-]{1,64}", path):
            return "post"
        if re.fullmatch(r"/t/[\w-]{1,64}", path):
            return "post"
        if re.fullmatch(r"/share/[\w-]{1,64}", path):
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
                        location = response.headers.get("location")
                        if not location:
                            return None
                        target = urljoin(url, location)
                        if urlparse(target).scheme != "https" or platform(target) != original_site:
                            return None
                        url = target
                        continue
                    response.raise_for_status()
                    return url if post_kind(url) else None
    except httpx.HTTPError:
        logger.warning("Não foi possível resolver link de %s", original_site)
    return None


def _image_url(value, site):
    return media_url(value, site, "photo")


def _walk(node, _depth=0, _budget=None):
    if _budget is None:
        _budget = [200_000]
    if _depth > 64 or _budget[0] <= 0:
        return
    _budget[0] -= 1
    if isinstance(node, dict):
        yield node
        for value in node.values():
            if _budget[0] <= 0:
                return
            yield from _walk(value, _depth + 1, _budget)
    elif isinstance(node, list):
        for value in node:
            if _budget[0] <= 0:
                return
            yield from _walk(value, _depth + 1, _budget)


_USEFUL_JSON_KEYS = frozenset((
    "shortcode_media", "xdt_shortcode_media", "xig_polaris_media",
    "viewer_image", "attachments", "all_subattachments",
    "browser_native_hd_url", "browser_native_sd_url", "playable_url",
))


def _useful_root(root, budget=None):
    if budget is None:
        budget = [5_000]
    return any(_USEFUL_JSON_KEYS.intersection(node) for node in _walk(root, _budget=budget))


def _json_roots(soup):
    decoder = json.JSONDecoder()
    roots = 0
    useful = 0
    attempts = 0
    literals = 0
    scanned_literals = 0
    decoded_attempts = 0
    scanned_chars = 0
    useful_budget = [200_000]
    for script in soup.find_all("script")[:256]:
        if roots >= 128 or useful >= 32 or scanned_chars >= 8 * 1024 * 1024:
            break
        text = script.string or script.get_text() or ""
        if len(text) > 4 * 1024 * 1024:
            continue
        scanned_chars += len(text)
        script_roots = 0
        script_useful = 0
        parsed = False
        try:
            root = json.loads(text)
            parsed = True
            roots += 1
            script_roots += 1
            found_useful = _useful_root(root, useful_budget)
            useful += found_useful
            script_useful += found_useful
            yield root
        except (ValueError, TypeError, RecursionError):
            pass
        # JSON atribuído por JavaScript no embed.
        end = len(text) if parsed else 0
        for match in re.finditer(r"\{", text):
            if roots >= 128 or script_roots >= 32 or useful >= 32 or script_useful >= 8 or attempts >= 512:
                break
            if match.start() < end:
                continue
            attempts += 1
            try:
                root, end = decoder.raw_decode(text, match.start())
            except (ValueError, RecursionError):
                continue
            roots += 1
            script_roots += 1
            found_useful = _useful_root(root, useful_budget)
            useful += found_useful
            script_useful += found_useful
            yield root
        if roots >= 128 or script_roots >= 32 or useful >= 32 or script_useful >= 8:
            continue
        if not any(key in text for key in ("shortcode_media", "gql_data", "viewer_image")):
            continue
        # Decodifica gql_data escapado, preservando Unicode e URLs assinadas.
        for match in re.finditer(r'"(?:\\.|[^"\\])*"', text):
            scanned_literals += 1
            if (roots >= 128 or script_roots >= 32 or useful >= 32 or script_useful >= 8 or literals >= 1024
                    or scanned_literals > 50_000 or decoded_attempts >= 512):
                break
            literal = match.group()
            if not any(key in literal for key in ("shortcode_media", "gql_data", "viewer_image")):
                continue
            literals += 1
            try:
                decoded = json.loads(literal)
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(decoded, str) or len(decoded) > 4 * 1024 * 1024:
                continue
            for start in re.finditer(r"\{", decoded):
                if decoded_attempts >= 512:
                    break
                decoded_attempts += 1
                try:
                    root, _end = decoder.raw_decode(decoded, start.start())
                except (ValueError, RecursionError):
                    continue
                roots += 1
                script_roots += 1
                found_useful = _useful_root(root, useful_budget)
                useful += found_useful
                script_useful += found_useful
                yield root
                break


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _instagram_media(roots, code):
    budget = [200_000]
    unidentified_seen = False
    for root_index, root in enumerate(roots):
        for node in _walk(root, _budget=budget):
            candidate = node.get("shortcode_media") or node.get("xdt_shortcode_media") or node.get('xig_polaris_media')
            explicit = isinstance(candidate, dict)
            if not explicit:
                candidate = node
            identity = candidate.get("shortcode") or candidate.get("code")
            if identity != code:
                if identity is not None or not explicit or root_index or unidentified_seen:
                    continue
                unidentified_seen = True
            if 'if_not_gated_logged_out' in candidate:
                product = candidate.get('if_not_gated_logged_out')
                if not isinstance(product, dict):
                    ruling = _dict(candidate.get('gating_ruling'))
                    reason = ' '.join(str(ruling.get(k) or '') for k in ('title', 'description')).lower()
                    if reason.strip():
                        raise PostAccessError('age_restricted' if re.search(r'\bage\b|\bidade\b', reason) else 'restricted')
                    continue
                product_code = product.get('code') or product.get('shortcode')
                if product_code is not None and product_code != code:
                    continue
                candidate = product
            children = _list(_dict(candidate.get("edge_sidecar_to_children")).get("edges"))
            items = [edge.get("node") for edge in children if isinstance(edge, dict)]
            if not items:
                items = _list(candidate.get("carousel_media")) or [candidate]
            owner = _dict(candidate.get('owner') or candidate.get('user'))
            author = _author_name(owner.get('username'))
            media = []
            for item in items[:20]:
                if not isinstance(item, dict):
                    continue
                video = (item.get("is_video") or item.get("media_type") == 2
                         or item.get("__typename") in ("GraphVideo", "XDTGraphVideo"))
                kind = "video" if video else "photo"
                direct = item.get("video_url") if video else item.get("display_url")
                if not direct:
                    candidates = (_list(item.get("video_versions")) if video else
                                  _list(item.get("display_resources")) or
                                  _list(_dict(item.get("image_versions2")).get("candidates")))
                    candidates = [c for c in candidates if isinstance(c, dict)]
                    if candidates:
                        best = max(candidates, key=lambda c: _number(c.get("width") or c.get("config_width"))
                                   * _number(c.get("height") or c.get("config_height")))
                        direct = best.get("url") or best.get("src")
                direct = media_url(direct, "instagram", kind)
                if direct:
                    media.append(PostMedia(kind, direct, author))
            if media:
                return media
    return []


def parse_post_media(page, url):
    site, kind = platform(url), post_kind(url)
    if site not in ("instagram", "facebook", "x") or kind is None:
        return []
    soup = BeautifulSoup(page, "html.parser")
    author = ''
    if site == 'instagram':
        owner = soup.select_one('meta[property="instapp:owner_user_name"]')
        username = soup.select_one('.UsernameText, a.Username')
        author = _author_name(owner.get('content') if owner else username.get_text() if username else '')
    if site == "instagram" and kind in ("post", "video"):
        code = urlparse(url).path.strip("/").split("/")[-1]
        media = _instagram_media(_json_roots(soup), code)
        if media:
            return [PostMedia(m.kind, m.url, m.author or author) for m in media[:20]]
        # O fallback só é foto quando o próprio embed declara GraphImage.
        if soup.select_one('[data-media-type="GraphImage"]'):
            for image in soup.select('img.EmbeddedMediaImage, [class^="Content"] img, img[class^="Content"]'):
                direct = _image_url(image.get("src"), site)
                if direct:
                    return [PostMedia("photo", direct, author)]
        # Se era um reel sem dados, não usar a foto de capa como resultado.
        if kind == "video":
            return []
    if site == "facebook":
        # Chaves de mídia do player, em vez da miniatura og:image de um reel.
        budget = [200_000]
        for root in _json_roots(soup):
            for node in _walk(root, _budget=budget):
                direct = next((media_url(node.get(key), site, "video") for key in
                               ("browser_native_hd_url", "browser_native_sd_url", "playable_url")
                               if media_url(node.get(key), site, "video")), "")
                if direct:
                    owner = node.get('owner') or node.get('author') or {}
                    author = _author_name(owner.get('username') or owner.get('name')) if isinstance(owner, dict) else ''
                    return [PostMedia("video", direct, author)]
    return [PostMedia("photo", u, author) for u in parse_post_images(page, url, limit=20)]


def parse_post_images(page, url, limit=10):
    site, kind = platform(url), post_kind(url)
    if site not in ("instagram", "facebook", "x") or kind not in ("post", "photo", "short"):
        return []
    soup = BeautifulSoup(page, "html.parser")
    urls = []

    def add(value):
        value = _image_url(value, site)
        if value and value not in urls:
            urls.append(value)

    if site == "instagram":
        code = urlparse(url).path.strip("/").split("/")[-1]
        for item in _instagram_media(_json_roots(soup), code):
            if item.kind == "photo":
                add(item.url)
        if not urls:
            for img in soup.select("img.EmbeddedMediaImage"):
                add(img.get("src"))
    elif site == "facebook":
        requested = (parse_qs(urlparse(url).query).get("fbid") or
                     [urlparse(url).path.rstrip("/").split("/")[-1]])[0]
        budget = [200_000]
        for root in _json_roots(soup):
            for node in _walk(root, _budget=budget):
                # Fotos dentro de anexos, não avatars ou miniaturas de links.
                attachments = node.get("attachments") or node.get("all_subattachments")
                if isinstance(attachments, (dict, list)):
                    for item in _walk(attachments, _budget=budget):
                        if item.get("__typename") == "Photo":
                            add(_dict(item.get("image")).get("uri"))
                if node.get("__typename") == "Photo" and str(node.get("id")) == requested:
                    add(_dict(node.get("image")).get("uri"))
                add(_dict(node.get("viewer_image")).get("uri"))
    # OG sozinho só é suficiente para URL explícita de foto do Facebook ou
    # mídia hospedada em /media/ do X; nunca para perfil, card ou reel.
    if site == "x" or site == "facebook" and kind == "photo" and not urls:
        for tag in soup.select('meta[property="og:image"], meta[name="twitter:image"]'):
            add(tag.get("content"))
    return urls[:limit]


async def _x_images(client, url, limit):
    match = re.search(r"/status/(\d{1,25})", url)
    if not match:
        return None
    tid = match.group(1)
    for api in ("https://api.fxtwitter.com", "https://api.vxtwitter.com"):
        try:
            response = await _bounded_response(client, "GET", f"{api}/i/status/{tid}")
            response.raise_for_status()
            data = _dict(response.json())
            tweet = _dict(data.get("tweet") or data)
            photos = _list(_dict(tweet.get("media")).get("photos"))
            photos = [photo for photo in photos if isinstance(photo, dict)]
            photos += [m for m in _list(tweet.get("media_extended"))
                       if isinstance(m, dict) and m.get("type") == "image"]
            urls = list(dict.fromkeys(u for photo in photos
                                     if (u := _image_url(photo.get("url"), "x"))))
            if urls:
                return urls[:limit]
            if str(tweet.get("id") or tweet.get("tweetID")) == tid:
                return []  # Post sem fotos: não tenta baixar a prévia do link.
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as e:
            logger.warning("X fotos via API alternativa falhou: %s", e)
            continue
    return None


async def fetch_post_images(url, limit=10):
    site = platform(url)
    if site not in ("instagram", "facebook", "x") or post_kind(url) not in ("post", "photo"):
        return []
    try:
        async with httpx.AsyncClient(timeout=12,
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
                try:
                    page = await _public_page(client, target, site)
                except httpx.HTTPError:
                    continue
                if page:
                    photos = await asyncio.to_thread(parse_post_images, page, url, limit)
                    if photos:
                        return photos
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        logger.warning("Falha ao consultar fotos públicas de %s", site, exc_info=True)
    return []


async def _bounded_response(client, method, url, browser=None, **kwargs):
    """Respostas de extração limitadas a 4 MiB, também no transporte de navegador."""
    data = bytearray()
    limit = 4 * 1024 * 1024
    if browser is not None:
        overflow = False
        def collect(chunk):
            nonlocal overflow
            if len(data) + len(chunk) > limit:
                overflow = True
                return 0  # libcurl aborta a transferência em vez de acumular mais dados.
            data.extend(chunk)
            return len(chunk)
        try:
            response = await browser.request(method, url, allow_redirects=False,
                                             content_callback=collect, **kwargs)
        except Exception as error:
            if overflow:
                raise ValueError('Resposta de extração grande demais') from error
            raise httpx.RequestError('Falha na consulta com transporte de navegador') from error
        if overflow:
            raise ValueError('Resposta de extração grande demais')
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ('content-encoding', 'content-length')}
        return httpx.Response(response.status_code, headers=headers,
                              content=bytes(data), request=httpx.Request(method, url))
    async with client.stream(method, url, follow_redirects=False, **kwargs) as response:
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > limit:
                raise ValueError('Resposta de extração grande demais')
            data.extend(chunk)
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ('content-encoding', 'content-length')}
        return httpx.Response(response.status_code, headers=headers,
                              content=bytes(data), request=response.request)


async def _public_page(client, url, site, browser=None):
    """Limita HTML e redirecionamentos; páginas de login não viram publicações."""
    for _ in range(5):
        response = await _bounded_response(client, "GET", url, browser)
        if response.is_redirect:
            location = response.headers.get("location")
            if not location:
                return ""
            url = urljoin(url, location)
            if urlparse(url).scheme != "https" or platform(url) != site:
                return ""
            continue
        response.raise_for_status()
        return response.text
    return ""


async def _bounded_redirect_url(client, url, site, headers=None):
    for _ in range(5):
        response = await _bounded_response(client, "GET", url, headers=headers)
        if not response.is_redirect:
            return url
        location = response.headers.get("location")
        if not location:
            return None
        url = urljoin(url, location)
        if urlparse(url).scheme != "https" or platform(url) != site:
            return None
    return None


def _x_post_media(data, tid):
    data = _dict(data)
    tweet = _dict(data.get("tweet") or data)
    if str(tweet.get("id") or tweet.get("tweetID")) != tid:
        return []
    payload = _dict(tweet.get("media"))
    items = _list(payload.get("all")) or _list(tweet.get("media_extended"))
    if not items:
        items = [dict(m, type="photo") for m in _list(payload.get("photos")) if isinstance(m, dict)]
        items += [dict(m, type="video") for m in _list(payload.get("videos")) if isinstance(m, dict)]
    result = []
    author = _author_name(_dict(tweet.get('author')).get('screen_name') or tweet.get('user_screen_name'))
    for item in items[:20]:
        if not isinstance(item, dict):
            continue
        kind = "photo" if item.get("type") in ("photo", "image") else "video"
        direct = item.get("url")
        variants = [v for v in _list(item.get("variants")) if isinstance(v, dict)
                    and v.get("content_type") in (None, "video/mp4")
                    and media_url(v.get("url"), "x", "video")]
        if kind == "video" and variants:
            direct = max(variants, key=lambda v: _number(v.get("bitrate"))).get("url")
        direct = media_url(direct, "x", kind)
        if direct:
            result.append(PostMedia(kind, direct, author))
    return result


def _threads_fragment_media(fragment, author):
    text = html.unescape(fragment or "").replace("\\/", "/")
    media = []
    seen = set()
    pattern = re.compile(
        r"https://[^\s\"'<>]+\.mp4(?:\?[^\s\"'<>]*)?"
        r"|<img[^>]+src\s*=\s*(?:\"([^\"]+)\"|'([^']+)')", re.I)
    for match in pattern.finditer(text):
        if match.group(1) or match.group(2):
            direct = media_url(match.group(1) or match.group(2), "threads", "photo")
            kind = "photo"
            if not direct or "s100x100" in direct or "/t1.6435-9/" in direct:
                continue
        else:
            direct = media_url(match.group(), "threads", "video")
            kind = "video"
            if not direct:
                continue
        if direct not in seen:
            seen.add(direct)
            media.append(PostMedia(kind, direct, author))
    return media[:20]


def _threads_embed_media(page, code=None):
    page = page or ""
    refs = re.findall(r"/@([\w.]{1,64})/post/([\w-]{1,64})", page)
    codes = {ref_code for _author, ref_code in refs}
    codes.update(re.findall(r"/t/([\w-]{1,64})(?:[\"'/?#\s<>]|$)", page))
    if code is None and len(codes) == 1:
        code = next(iter(codes))
    authors = {author for author, ref_code in refs if ref_code == code}
    author = next(iter(authors)) if len(authors) == 1 else ""
    if code and codes and code not in codes:
        return []
    if code:
        soup = BeautifulSoup(page, "html.parser")
        candidates = []
        for element in soup.find_all(True)[:5000]:
            values = []
            for value in element.attrs.values():
                values.extend(value if isinstance(value, list) else [value])
            if any(isinstance(value, str) and (f"/post/{code}" in value or f"/t/{code}" in value)
                   for value in values):
                candidates.append(element)
                if len(candidates) >= 10:
                    break
        for candidate in candidates:
            block = candidate
            for _depth in range(9):
                if block is None:
                    break
                if getattr(block, "name", None) in ("html", "body") and len(page) > 512 * 1024:
                    break
                fragment = str(block)
                if len(fragment) > 512 * 1024:
                    break
                block_codes = set(re.findall(r"/@[\w.]{1,64}/post/([\w-]{1,64})", fragment))
                block_codes.update(re.findall(r"/t/([\w-]{1,64})(?:[\"'/?#\s<>]|$)", fragment))
                if block_codes - {code}:
                    break
                media = _threads_fragment_media(fragment, author)
                if media:
                    return media
                block = block.parent
    media = _threads_fragment_media(page, author)
    return media if len(media) == 1 else []


def _threads_code_from_url(url, require_https=True):
    if platform(url) != "threads" or require_https and urlparse(url).scheme != "https":
        return None
    found = re.search(r"/(?:post|t)/([\w-]{1,64})(?:/|$)", urlparse(url).path)
    return found.group(1) if found else None


def _threads_com_url(url):
    if not isinstance(url, str) or platform(url) != "threads":
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "threads.com" or host.endswith(".threads.com"))


def _threads_share_code(url):
    if platform(url) != "threads":
        return None
    code = _threads_code_from_url(url, require_https=False)
    if code:
        return code
    final = None
    try:
        with httpx.Client(timeout=10, headers={"User-Agent": UA}) as client:
            current = url
            for _ in range(5):
                with client.stream("GET", current, follow_redirects=False) as response:
                    if not response.is_redirect:
                        final = current if _threads_com_url(current) else None
                        break
                    location = response.headers.get("location")
                    if not location:
                        return None
                    target = urljoin(current, location)
                    if urlparse(target).scheme != "https" or platform(target) != "threads":
                        return None
                    code = _threads_code_from_url(target)
                    if code:
                        return code
                    current = target
            else:
                return None
    except httpx.HTTPError:
        return None
    if not final:
        return None
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True,
                               "socket_timeout": 10}) as ydl:
            try:
                info = ydl.extract_info(final, download=False)
            except Exception as error:
                for candidate in re.findall(r"https://[^\s\"'<>]+", str(error)):
                    code = _threads_code_from_url(candidate.rstrip(").,"))
                    if code:
                        return code
                return None
            if isinstance(info, dict):
                return _threads_code_from_url(info.get("webpage_url") or "")
    except Exception:
        return None
    return None


def _threads_shortcode_id(code):
    if not isinstance(code, str) or not 1 <= len(code) <= 64:
        return None
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    value = 0
    for char in code:
        if char not in alphabet:
            return None
        value = value * 64 + alphabet.index(char)
    return str(value) if value else None


def _threads_graphql_items(data):
    data = _dict(_dict(_dict(data).get("data")).get("data"))
    edges = _list(data.get("edges"))
    if not edges or not isinstance(edges[0], dict):
        return []
    thread_items = _list(_dict(edges[0].get("node")).get("thread_items"))
    if not thread_items or not isinstance(thread_items[0], dict):
        return []
    post = _dict(thread_items[0].get("post"))
    if not post:
        return []
    author = _author_name(_dict(post.get("user")).get("username"))
    def item_media(item):
        if not isinstance(item, dict):
            return None
        videos = [v for v in _list(item.get("video_versions")) if isinstance(v, dict)]
        if videos:
            direct = media_url(videos[0].get("url"), "threads", "video")
            if direct:
                return PostMedia("video", direct, author)
        candidates = [c for c in _list(_dict(item.get("image_versions2")).get("candidates"))
                      if isinstance(c, dict)]
        if candidates:
            direct = media_url(candidates[0].get("url"), "threads", "photo")
            if direct:
                return PostMedia("photo", direct, author)
        return None
    carousel = _list(post.get("carousel_media"))
    if carousel:
        return [m for m in (item_media(item) for item in carousel[:20]) if m]
    media = item_media(post)
    return [media] if media else []


_THREAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en",
    "Sec-Ch-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-UA-Mobile": "?0",
    "Sec-Ch-UA-Platform": '"Windows"',
}


async def _threads_graphql_media(client, code):
    post_id = _threads_shortcode_id(code)
    if not post_id:
        return []
    lsd = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    variables = json.dumps({
        "first": 1, "postID": post_id,
        "__relay_internal__pv__BarcelonaIsLoggedInrelayprovider": False,
        "__relay_internal__pv__BarcelonaIsThreadContextHeaderEnabledrelayprovider": False,
        "__relay_internal__pv__BarcelonaIsThreadContextHeaderFollowButtonEnabledrelayprovider": False,
        "__relay_internal__pv__BarcelonaUseCometVideoPlaybackEnginerelayprovider": False,
        "__relay_internal__pv__BarcelonaOptionalCookiesEnabledrelayprovider": False,
        "__relay_internal__pv__BarcelonaIsViewCountEnabledrelayprovider": False,
        "__relay_internal__pv__BarcelonaShouldShowFediverseM075Featuresrelayprovider": False,
    })
    headers = dict(_THREAD_HEADERS)
    headers.update({"Content-Type": "application/x-www-form-urlencoded",
                    "X-Fb-Lsd": lsd, "X-Ig-App-Id": "238260118697367",
                    "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"})
    try:
        response = await _bounded_response(
            client, "POST", "https://www.threads.com/api/graphql",
            data={"variables": variables, "doc_id": "7448594591874178", "lsd": lsd},
            headers=headers)
        response.raise_for_status()
        return _threads_graphql_items(response.json())
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as e:
        logger.warning("Threads GraphQL falhou: %s", e)
        return []


def _x_graphql_items(data, tid):
    result = _dict(_dict(_dict(data).get("data")).get("tweetResult")).get("result")
    result = _dict(result)
    if not result or result.get("reason") == "NsfwLoggedOut":
        return []
    def media_of(node):
        legacy = _dict(_dict(node).get("legacy"))
        return _list(_dict(legacy.get("extended_entities")).get("media"))
    media = media_of(result)
    source = result
    if not media:
        quoted = _dict(_dict(result.get("quoted_status_result")).get("result"))
        media = media_of(quoted)
        source = quoted
    core = _dict(source.get("core"))
    user_result = _dict(_dict(core.get("user_results")).get("result"))
    author = _author_name(_dict(user_result.get("legacy")).get("screen_name"))
    items = []
    for item in media[:20]:
        if not isinstance(item, dict):
            continue
        availability = _dict(item.get("ext_media_availability")).get("status") or ""
        if availability and availability != "Available":
            continue
        if item.get("type") == "photo":
            direct = media_url(item.get("media_url_https"), "x", "photo")
            if direct:
                items.append(PostMedia("photo", direct, author))
        elif item.get("type") in ("video", "animated_gif"):
            variants = [v for v in _list(_dict(item.get("video_info")).get("variants"))
                        if isinstance(v, dict) and v.get("content_type") == "video/mp4"
                        and media_url(v.get("url"), "x", "video")]
            if variants:
                direct = max(variants, key=lambda v: _number(v.get("bitrate"))).get("url")
                direct = media_url(direct, "x", "video")
                if direct:
                    items.append(PostMedia("video", direct, author))
    return items


async def _x_graphql_media(client, tid):
    bearer = (os.getenv("X_BEARER_TOKEN") or "").strip()
    if not bearer:
        return []
    base_headers = {"Authorization": f"Bearer {bearer}",
                    "x-twitter-client-language": "en",
                    "x-twitter-active-user": "yes",
                    "content-type": "application/json"}
    try:
        response = await _bounded_response(
            client, "POST", "https://api.twitter.com/1.1/guest/activate.json",
            headers=base_headers)
        response.raise_for_status()
        guest = _dict(response.json()).get("guest_token") or ""
        if not guest:
            return []
        headers = dict(base_headers)
        headers.update({"x-guest-token": guest, "cookie": f"guest_id=v1:{guest};"})
        variables = {"tweetId": tid, "includePromotedContent": False,
                     "withCommunity": False, "withVoice": False}
        features = {
            "creator_subscriptions_tweet_preview_api_enabled": True,
            "c9s_tweet_anatomy_moderator_badge_enabled": True,
            "tweetypie_unmention_optimization_enabled": True,
            "responsive_web_edit_tweet_api_enabled": True,
            "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
            "view_counts_everywhere_api_enabled": True,
            "longform_notetweets_consumption_enabled": True,
            "responsive_web_twitter_article_tweet_consumption_enabled": False,
            "tweet_awards_web_tipping_enabled": False,
            "responsive_web_home_pinned_timelines_enabled": True,
            "freedom_of_speech_not_reach_fetch_enabled": True,
            "standardized_nudges_misinfo": True,
            "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
            "longform_notetweets_rich_text_read_enabled": True,
            "longform_notetweets_inline_media_enabled": True,
            "responsive_web_graphql_exclude_directive_enabled": True,
            "verified_phone_label_enabled": False,
            "responsive_web_media_download_video_enabled": False,
            "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
            "responsive_web_graphql_timeline_navigation_enabled": True,
            "responsive_web_enhance_cards_enabled": False,
        }
        field_toggles = {"withArticleRichContentState": True}
        response = await _bounded_response(
            client, "GET",
            "https://twitter.com/i/api/graphql/2ICDjqPd81tulZcYrtpTuQ/TweetResultByRestId",
            params={"variables": json.dumps(variables), "features": json.dumps(features),
                    "fieldToggles": json.dumps(field_toggles)},
            headers=headers)
        response.raise_for_status()
        return _x_graphql_items(response.json(), tid)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as e:
        logger.warning("X GraphQL falhou: %s", e)
        return []


async def _x_api_media(client, api, tid):
    try:
        response = await _bounded_response(client, "GET", f"{api}/status/{tid}")
        response.raise_for_status()
        return _x_post_media(response.json(), tid)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as e:
        logger.warning("X API alternativa falhou: %s", e)
        return []


async def resolve_threads_post_url(url):
    try:
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": UA}) as client:
            headers = dict(_THREAD_HEADERS)
            headers.update({"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
                            "Sec-Fetch-Dest": "document"})
            target = await _bounded_redirect_url(client, url, "threads", headers)
            code = _threads_code_from_url(target or "")
            if code:
                return "https://www.threads.com/t/" + code + "/"
            url = target or url
    except httpx.HTTPError:
        pass
    code = await asyncio.to_thread(_threads_share_code, url)
    if code:
        return "https://www.threads.com/t/" + code + "/"
    return None


async def _fetch_post_media(url):
    site, kind = platform(url), post_kind(url)
    if site not in ("instagram", "facebook", "x", "tiktok", "threads") or kind is None:
        return []
    if site == "threads":
        path = urlparse(url).path.rstrip("/").split("/")
        code = path[-1] if kind == "post" else None
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": UA}) as client:
            if code is None:
                try:
                    headers = dict(_THREAD_HEADERS)
                    headers.update({"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
                                    "Sec-Fetch-Dest": "document"})
                    target = await _bounded_redirect_url(client, url, "threads", headers)
                    code = _threads_code_from_url(target or "") or await asyncio.to_thread(_threads_share_code, target or url)
                except httpx.HTTPError:
                    code = await asyncio.to_thread(_threads_share_code, url)
            if not code:
                return []
            media = await _threads_graphql_media(client, code)
            if media:
                return media
            try:
                response = await _bounded_response(
                    client, "GET", f"https://www.threads.com/t/{code}/embed",
                    headers={"User-Agent": "facebookexternalhit/1.1"})
                response.raise_for_status()
                return await asyncio.to_thread(_threads_embed_media, response.text, code)
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (502, 503):
                    raise
                logger.warning("Threads embed falhou: %s", e)
                return []
            except (httpx.HTTPError, ValueError) as e:
                logger.warning("Threads embed falhou: %s", e)
                return []
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(timeout=10, headers={"User-Agent": UA}))
        browser = None
        if site in ('instagram', 'facebook') and BrowserSession is not None:
            # Usa apenas sessão anônima nova. Não lê cookies de navegador/YouTube.
            browser = await stack.enter_async_context(BrowserSession(impersonate='chrome', timeout=10))
        if site == "x":
            tid = re.search(r"/status/(\d{1,25})", url).group(1)
            media = await _x_graphql_media(client, tid)
            if media:
                return media
            results = await asyncio.gather(
                _x_api_media(client, "https://api.fxtwitter.com", tid),
                _x_api_media(client, "https://api.vxtwitter.com", tid))
            for result in results:
                if result:
                    return result
            return []
        if site == "tiktok":
            response = await _bounded_response(client, "POST", "https://tikwm.com/api/", data={"url": url, "hd": "1"})
            response.raise_for_status()
            data = _dict(_dict(response.json()).get("data"))
            author = _author_name(_dict(data.get('author')).get('unique_id'))
            images = _list(data.get("images"))
            if images:
                return [PostMedia("photo", direct, author) for u in images[:20]
                        if (direct := media_url(u, site, "photo"))]
            direct = media_url(data.get("hdplay") or data.get("play"), site, "video")
            return [PostMedia("video", direct, author)] if direct else []

        targets = [url]
        if site == "instagram" and kind in ("post", "video"):
            code = urlparse(url).path.strip("/").split("/")[-1]
            targets.insert(0, f"https://www.instagram.com/p/{code}/embed/captioned/")
        status_error = None
        for target in targets:
            try:
                page = await _public_page(client, target, site, browser)
                media = await asyncio.to_thread(parse_post_media, page, url)
                if media:
                    return media
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (502, 503):
                    status_error = e
                logger.warning("Página pública de %s falhou: %s", site, e)
                continue
            except httpx.HTTPError as e:
                logger.warning("Página pública de %s falhou: %s", site, e)
                continue
        if status_error is not None and not (site == "instagram" and kind in ("post", "video")):
            raise status_error
        if site == "instagram" and kind in ("post", "video"):
            response = await _bounded_response(client, "POST", "https://www.instagram.com/graphql/query", browser, data={
                "doc_id": "8845758582119845",
                "variables": json.dumps({"shortcode": code, "fetch_comment_count": 0,
                                         "fetch_related_profile_media_count": 0,
                                         "parent_comment_count": None}),
            }, headers={"X-IG-App-ID": "936619743392459", "Referer": url})
            response.raise_for_status()
            return _instagram_media([response.json()], code)
    return []


async def fetch_post_media(url):
    """Extrai fotos e vídeos na ordem do post; yt-dlp continua como alternativa."""
    error = None
    deadline = asyncio.get_running_loop().time() + 30
    for attempt in range(2):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            error = asyncio.TimeoutError()
            break
        try:
            return await asyncio.wait_for(_fetch_post_media(url), timeout=remaining)
        except asyncio.TimeoutError as err:
            error = err
            break
        except httpx.TransportError as err:
            error = err
            remaining = deadline - asyncio.get_running_loop().time()
            if attempt == 0 and remaining > 1.5:
                await asyncio.sleep(1.5)
                continue
            break
        except httpx.HTTPStatusError as err:
            error = err
            remaining = deadline - asyncio.get_running_loop().time()
            if (attempt == 0 and err.response.status_code in (502, 503)
                    and remaining > 1.5):
                await asyncio.sleep(1.5)
                continue
            break
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as err:
            error = err
            break
    reason = (f'HTTP {error.response.status_code}' if isinstance(error, httpx.HTTPStatusError)
              else type(error).__name__)
    logger.warning("Extração direta indisponível para %s; tentando downloader | motivo=%s", platform(url), reason)
    return []
