import os
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from django.db import DatabaseError, connections
from playwright.sync_api import Error, sync_playwright
from wagtail.models import Page, Site

from .browser import inspect_page
from .runtime import http_origin
from .storage import publish


ADMIN_AND_AUTH_PATHS = (
    "/admin", "/django-admin", "/login", "/logout", "/signin", "/signout",
    "/transactional/signin", "/transactional/signout", "/transactional/logout",
)


def is_admin_or_auth(url):
    path = unquote(urlsplit(url).path).lower().rstrip("/")
    return any(path == prefix or path.startswith(prefix + "/") for prefix in ADMIN_AND_AUTH_PATHS)


def published_seeds(host, origin):
    site = Site.objects.filter(hostname=host).first() or Site.objects.filter(is_default_site=True).first()
    if site:
        for page in Page.objects.in_site(site).live().public():
            url = page.relative_url(site)
            if url:
                yield urljoin(origin + "/", url)


def read_published_seeds(host, origin):
    """Materialize published URLs in a synchronous thread separate from Playwright."""
    def read_urls():
        try:
            return list(published_seeds(host, origin))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(read_urls).result()


def enqueue_seeds(page, origin, enqueue, logger):
    """Read the sitemap, falling back to published pages when it is unavailable."""
    target = urlsplit(origin)
    sitemap = origin + "/sitemap.xml"

    def enqueue_on_origin(url, source, label):
        try:
            location = urlsplit(url)
        except ValueError:
            logger.warning("Skipped malformed seed URL from %s", source or label)
            return
        if location.hostname == target.hostname:
            # Sitemap and Wagtail URLs may use the site's public scheme and port.
            address = urlunsplit((
                target.scheme, target.netloc, location.path, location.query, location.fragment,
            ))
            enqueue(address, source, label)

    try:
        response = page.goto(sitemap, wait_until="domcontentloaded", timeout=15000)
        if response is None or not response.ok:
            status = response.status if response else "unknown"
            raise ValueError(f"Sitemap status: {status}")
        tree = ElementTree.fromstring(response.body())
        for element in tree.findall("{*}url/{*}loc"):
            if element.text:
                enqueue_on_origin(element.text, sitemap, "Sitemap entry")
    except (Error, ValueError, ElementTree.ParseError) as error:
        logger.warning("Sitemap unavailable: %s", error)
        try:
            for url in read_published_seeds(target.hostname, origin):
                enqueue_on_origin(url, "", "Published Wagtail page")
        except DatabaseError:
            logger.exception("Could not load published Wagtail pages")
        return [str(error)]
    return []


class LinkQueue:
    def __init__(self, logger):
        self.logger = logger
        self.pending = deque()
        self.references = defaultdict(list)
        self.seen = set()

    def enqueue(self, url, source, label):
        try:
            address, fragment = urldefrag(url)
            parsed = urlsplit(address)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return
            if parsed.username is not None or parsed.password is not None:
                self.logger.warning("Skipped a link containing credentials on %s", source)
                return
            _ = parsed.port  # Validate the port before queuing the address.
        except ValueError:
            self.logger.warning("Skipped malformed link on %s", source)
            return
        self.references[address].append({"source": source, "label": label, "fragment": fragment})
        if address not in self.seen:
            self.seen.add(address)
            self.pending.append(address)
            self.logger.debug("Queued %s from %s", address, source)

    def record_links(self, links, source):
        for href, label in links:
            if href:
                self.enqueue(href, source, label)


def proxy_settings(origin, proxy):
    target = urlsplit(origin)
    default_port = 443 if target.scheme == "https" else 80
    authority = target.netloc if target.port is not None else f"{target.netloc}:{default_port}"
    # Chromium treats a bypass entry without a port as a match on any port.
    proxy_bypass = f"<-loopback>,{target.scheme}://{authority}"
    return {"server": proxy, "bypass": proxy_bypass} if proxy else None


def route_browser_requests(context, proxy, is_internal, is_excluded, logger):
    def route_request(route):
        url = route.request.url
        if is_excluded(url) or (not proxy and not is_internal(url)):
            logger.debug("Blocked browser request to %s", url)
            route.abort()
        else:
            route.continue_()

    context.route("**/*", route_request)


def check_links(page, run, limit, logger, proxy, links, is_internal, is_excluded):
    results = {}
    anchors = {}
    checked = 0
    skipped = 0
    while links.pending and checked < limit:
        url = links.pending.popleft()
        result = {"url": url, "final_url": "", "status": None, "outcome": "", "screenshot": ""}
        results[url] = result
        if is_excluded(url):
            result["outcome"] = "Excluded admin or authentication route"
            logger.info("Excluded admin or authentication route %s", url)
            continue
        if not proxy and not is_internal(url):
            skipped += 1
            result["outcome"] = "External check disabled"
            continue
        checked += 1
        publish(run / "progress.json", {
            "stage": "Checking links", "checked": checked - 1, "queued": len(links.pending) + 1,
            "current_url": url,
        })
        logger.info("Checking %s (%d, queue %d)", url, checked, len(links.pending))
        started = monotonic()
        screenshot = run / "screenshots" / f"{checked}.jpg"
        ids = inspect_page(
            page, url, result, screenshot, logger, is_internal, is_excluded, links.record_links,
        )
        if ids is not None:
            anchors[url] = ids
        logger.info("Finished %s in %.2fs: %s", url, monotonic() - started, result["outcome"])
        publish(run / "progress.json", {
            "stage": "Checking links", "checked": checked, "queued": len(links.pending),
        })
    return results, anchors, skipped


def attach_references(results, anchors, references):
    for url, result in results.items():
        result["references"] = references[url]
        ids = anchors.get(url)
        for reference in result["references"]:
            fragment = reference["fragment"]
            if fragment and ids is not None:
                reference["anchor_missing"] = unquote(fragment) not in ids


def crawl(run, limit, logger, origin):
    logger.info("Starting scan for %s", origin)
    proxy = os.environ.get("LINK_CHECKER_EGRESS_PROXY")
    proxy_config = proxy_settings(origin, proxy)
    links = LinkQueue(logger)

    def is_internal(url):
        try:
            return http_origin(url) == origin
        except ValueError:
            return False

    def is_excluded(url):
        return is_internal(url) and is_admin_or_auth(url)

    links.enqueue(origin + "/", "", "Homepage")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("LINK_CHECKER_CHROMIUM"),
            proxy=proxy_config,
            args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"] if proxy else [],
        )
        try:
            chrome_major_version = browser.version.split(".", 1)[0]
            context = browser.new_context(
                accept_downloads=False,
                service_workers="block",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{chrome_major_version}.0.0.0 Safari/537.36"
                ),
            )
            route_browser_requests(context, proxy, is_internal, is_excluded, logger)
            page = context.new_page()
            page.set_default_timeout(5000)
            publish(run / "progress.json", {"stage": "Reading sitemap"})
            sitemap_errors = enqueue_seeds(page, origin, links.enqueue, logger)

            results, anchors, skipped = check_links(
                page, run, limit, logger, proxy, links, is_internal, is_excluded,
            )
        finally:
            browser.close()

    attach_references(results, anchors, links.references)
    return {
        "origin": origin,
        "state": "Partial" if links.pending or sitemap_errors or skipped else "Complete",
        "external_skipped": skipped,
        "results": list(results.values()),
        "pending": len(links.pending),
        "sitemap_errors": sitemap_errors,
    }
