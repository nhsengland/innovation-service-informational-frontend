"""Browser navigation, page inspection and screenshot capture."""

from playwright.sync_api import Error


def renders_html(response):
    content_type = response.headers.get("content-type", "").lower()
    disposition = response.headers.get("content-disposition", "").lower()
    return (
        response.status not in {204, 205}
        and "text/html" in content_type
        and not disposition.startswith("attachment")
    )


def navigate(page, url, result, logger):
    """Recover the HTTP response when Chromium treats navigation as a download."""
    response = None
    non_document = None

    def track_response(candidate):
        nonlocal non_document
        request = candidate.request
        if not request.is_navigation_request() or request.frame != page.main_frame:
            return
        if 300 <= candidate.status < 400:
            return
        if not renders_html(candidate):
            non_document = candidate

    page.on("response", track_response)
    try:
        for attempt in range(2):
            non_document = None
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=15000)
                if response and response.status not in {408, 429, 500, 502, 503, 504}:
                    break
            except Error as error:
                if non_document:
                    response = non_document
                    break
                logger.warning("Navigation attempt %d failed for %s: %s", attempt + 1, url, error)
                if attempt == 1:
                    result["reason"] = str(error)
                    result["outcome"] = (
                        "Proxy tunnel failed" if "ERR_TUNNEL_CONNECTION_FAILED" in result["reason"]
                        else "Navigation failed"
                    )
                    return None
            logger.info("Transient navigation result for %s, attempt %d", url, attempt + 1)
    finally:
        page.remove_listener("response", track_response)
    if response is None:
        result["outcome"] = "No HTTP response"
    return response


def redirect_chain(response):
    chain = []
    request = response.request
    while request:
        chain.append(request.url)
        request = request.redirected_from
    return list(reversed(chain))


def http_outcome(response):
    if response.headers.get("x-squid-error", "").startswith("ERR_ACCESS_DENIED"):
        return "Blocked by outbound proxy"
    if response.status in {401, 403, 429}:
        return "Access restricted"
    if response.status >= 500 or response.status == 408:
        return "Temporary HTTP failure"
    if not response.ok:
        return "HTTP failure"
    return "Empty response" if response.status in {204, 205} else "HTTP success"


def collect_links_and_anchors(page, record_links):
    links = page.locator("a[href], area[href]").evaluate_all(
        """nodes => nodes.map(node => {
            const label = node.innerText || node.getAttribute('aria-label')
                || node.querySelector('img')?.alt || '';
            return [node.href, label.trim()];
        })"""
    )
    record_links(links, page.url)
    return set(page.locator("[id], a[name]").evaluate_all(
        "(nodes) => nodes.flatMap(n => [n.id, n.getAttribute('name')].filter(Boolean))"
    ))


def capture_screenshot(page, url, result, screenshot, logger):
    page.evaluate("""async () => {
        for (let i = 0; i < 30 && i * innerHeight < document.body.scrollHeight; i++) {
            scrollTo(0, i * innerHeight);
            await new Promise(resolve => setTimeout(resolve, 75));
        }
        scrollTo(0, 0);
    }""")
    try:
        page.wait_for_function(
            "() => [...document.images].every(img => img.loading === 'lazy' || img.complete)",
            timeout=3000,
        )
    except Error:
        result["capture_note"] = "Some images did not finish loading"
    page.screenshot(path=screenshot, type="jpeg", quality=75, full_page=True)
    result["screenshot"] = screenshot.name
    logger.debug("Saved screenshot %s for %s", screenshot.name, url)


def inspect_page(page, url, result, screenshot, logger, is_internal, is_excluded, record_links):
    response = navigate(page, url, result, logger)
    if response is None:
        return None

    result.update(final_url=response.url, status=response.status)
    result["redirects"] = redirect_chain(response)
    logger.info("HTTP %s for %s via %s", response.status, page.url, result["redirects"])
    if is_excluded(response.url) or is_excluded(page.url):
        result["outcome"] = "Redirected to excluded admin or authentication route"
        return None
    html = renders_html(response)
    result["outcome"] = http_outcome(response)
    if not html:
        result["screenshot_note"] = "Screenshot unavailable for non-HTML responses."
        return None

    anchors = None
    try:
        try:
            page.locator("body").wait_for(state="visible", timeout=4000)
        except Error:
            result["capture_note"] = "Page body did not become visible"
        if response.ok and is_internal(page.url):
            anchors = collect_links_and_anchors(page, record_links)
        capture_screenshot(page, url, result, screenshot, logger)
    except Error as error:
        result["capture_note"] = str(error)
        logger.warning("Content or screenshot failed for %s: %s", url, error)
    return anchors
