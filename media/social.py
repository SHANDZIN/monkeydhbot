"""Links de publicações e fotos públicas; perfis e prévias não são mídia."""
import asyncio
import html
import json
import logging
import re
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
                    return url if post_kind(url) else None
    except httpx.HTTPError:
        logger.warning("Não foi possível resolver link de %s", original_site)
    return None


def _image_url(value, site):
    return media_url(value, site, "photo")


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
        parsed = False
        try:
            yield json.loads(text)
            parsed = True
        except (ValueError, TypeError):
            pass
        # JSON atribuído por JavaScript no embed.
        end = len(text or "") if parsed else 0
        for match in re.finditer(r'[\{]', text or ""):
            if match.start() < end:
                continue
            try:
                root, size = json.JSONDecoder().raw_decode(text[match.start():])
                yield root
                end = match.start() + size
            except ValueError:
                continue
        # Decodifica gql_data escapado, preservando Unicode e URLs assinadas.
        for match in re.finditer(r'"(?:\\.|[^"\\])*"', text or ""):
            literal = match.group()
            if not any(key in literal for key in ("shortcode_media", "gql_data", "viewer_image")):
                continue
            try:
                decoded = json.loads(literal)
                for start in re.finditer(r'\{', decoded):
                    try:
                        root, _ = json.JSONDecoder().raw_decode(decoded[start.start():])
                        yield root
                        break
                    except ValueError:
                        continue
            except (ValueError, TypeError):
                continue


def _instagram_media(roots, code):
    for root in roots:
        for node in _walk(root):
            candidate = node.get("shortcode_media") or node.get("xdt_shortcode_media") or node.get('xig_polaris_media')
            if not isinstance(candidate, dict):
                candidate = node
            identity = candidate.get("shortcode") or candidate.get("code")
            if identity != code and not (identity is None and candidate is not node):
                continue
            if 'if_not_gated_logged_out' in candidate:
                product = candidate.get('if_not_gated_logged_out')
                if not isinstance(product, dict):
                    ruling = candidate.get('gating_ruling') or {}
                    reason = ' '.join(str(ruling.get(k) or '') for k in ('title', 'description')).lower()
                    if reason.strip():
                        raise PostAccessError('age_restricted' if re.search(r'\bage\b|\bidade\b', reason) else 'restricted')
                    continue
                product_code = product.get('code') or product.get('shortcode')
                if product_code is not None and product_code != code:
                    continue
                candidate = product
            children = (candidate.get("edge_sidecar_to_children") or {}).get("edges") or []
            items = ([e.get("node", {}) for e in children] if children
                     else candidate.get("carousel_media") or [candidate])
            owner = candidate.get('owner') or candidate.get('user') or {}
            author = _author_name(owner.get('username')) if isinstance(owner, dict) else ''
            media = []
            for item in items:
                video = (item.get("is_video") or item.get("media_type") == 2
                         or item.get("__typename") in ("GraphVideo", "XDTGraphVideo"))
                kind = "video" if video else "photo"
                direct = item.get("video_url") if video else item.get("display_url")
                if not direct:
                    candidates = (item.get("video_versions") or [] if video else
                                  item.get("display_resources") or
                                  (item.get("image_versions2") or {}).get("candidates") or [])
                    if candidates:
                        best = max(candidates, key=lambda c: (c.get("width") or c.get("config_width") or 0)
                                   * (c.get("height") or c.get("config_height") or 0))
                        direct = best.get("url") or best.get("src")
                media.append(PostMedia(kind, media_url(direct, "instagram", kind), author))
            if any(m.url for m in media):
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
            return [PostMedia(m.kind, m.url, m.author or author) for m in media]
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
        for root in _json_roots(soup):
            for node in _walk(root):
                direct = next((media_url(node.get(key), site, "video") for key in
                               ("browser_native_hd_url", "browser_native_sd_url", "playable_url")
                               if media_url(node.get(key), site, "video")), "")
                if direct:
                    owner = node.get('owner') or node.get('author') or {}
                    author = _author_name(owner.get('username') or owner.get('name')) if isinstance(owner, dict) else ''
                    return [PostMedia("video", direct, author)]
    return [PostMedia("photo", u, author) for u in parse_post_images(page, url, limit=50)]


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
                add((node.get("viewer_image") or {}).get("uri"))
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


async def _bounded_response(client, method, url, browser=None, **kwargs):
    """Respostas de extração limitadas a 4 MiB, também no transporte de navegador."""
    data = bytearray()
    limit = 4 * 1024 * 1024
    if browser is not None:
        def collect(chunk):
            if len(data) + len(chunk) > limit:
                return 0  # libcurl aborta a transferência em vez de acumular mais dados.
            data.extend(chunk)
            return len(chunk)
        try:
            response = await browser.request(method, url, allow_redirects=False,
                                             content_callback=collect, **kwargs)
        except Exception as error:
            raise httpx.RequestError('Falha na consulta com transporte de navegador') from error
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
            url = urljoin(url, response.headers.get("location", ""))
            if platform(url) != site:
                return ""
            continue
        response.raise_for_status()
        return response.text
    return ""


def _x_post_media(data, tid):
    tweet = data.get("tweet") or data
    if str(tweet.get("id") or tweet.get("tweetID")) != tid:
        return []
    payload = tweet.get("media") or {}
    items = payload.get("all") or tweet.get("media_extended")
    if not items:
        items = [dict(m, type="photo") for m in payload.get("photos", [])]
        items += [dict(m, type="video") for m in payload.get("videos", [])]
    result = []
    author = _author_name((tweet.get('author') or {}).get('screen_name') or tweet.get('user_screen_name'))
    for item in items:
        kind = "photo" if item.get("type") in ("photo", "image") else "video"
        direct = item.get("url")
        variants = [v for v in item.get("variants", [])
                    if v.get("content_type") in (None, "video/mp4")
                    and media_url(v.get("url"), "x", "video")]
        if kind == "video" and variants:
            direct = max(variants, key=lambda v: v.get("bitrate") or 0).get("url")
        result.append(PostMedia(kind, media_url(direct, "x", kind), author))
    return result if any(m.url for m in result) else []


async def _fetch_post_media(url):
    site, kind = platform(url), post_kind(url)
    if site not in ("instagram", "facebook", "x", "tiktok") or kind is None:
        return []
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(timeout=10, headers={"User-Agent": UA}))
        browser = None
        if site in ('instagram', 'facebook') and BrowserSession is not None:
            # Usa apenas sessão anônima nova. Não lê cookies de navegador/YouTube.
            browser = await stack.enter_async_context(BrowserSession(impersonate='chrome', timeout=10))
        if site == "x":
            tid = re.search(r"/status/(\d+)", url).group(1)
            response = await _bounded_response(client, "GET", f"https://api.fxtwitter.com/status/{tid}")
            response.raise_for_status()
            return _x_post_media(response.json(), tid)
        if site == "tiktok":
            response = await _bounded_response(client, "POST", "https://tikwm.com/api/", data={"url": url, "hd": "1"})
            response.raise_for_status()
            data = response.json().get("data") or {}
            author = _author_name((data.get('author') or {}).get('unique_id'))
            if data.get("images"):
                return [PostMedia("photo", media_url(u, site, "photo"), author) for u in data["images"]]
            direct = media_url(data.get("hdplay") or data.get("play"), site, "video")
            return [PostMedia("video", direct, author)] if direct else []

        targets = [url]
        if site == "instagram" and kind in ("post", "video"):
            code = urlparse(url).path.strip("/").split("/")[-1]
            targets.insert(0, f"https://www.instagram.com/p/{code}/embed/captioned/")
        for target in targets:
            try:
                page = await _public_page(client, target, site, browser)
                media = await asyncio.to_thread(parse_post_media, page, url)
                if media:
                    return media
            except httpx.HTTPError:
                continue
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
    try:
        return await asyncio.wait_for(_fetch_post_media(url), timeout=30)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, asyncio.TimeoutError) as error:
        reason = (f'HTTP {error.response.status_code}' if isinstance(error, httpx.HTTPStatusError)
                  else type(error).__name__)
        logger.warning("Extração direta indisponível para %s; tentando downloader | motivo=%s", platform(url), reason)
        return []
