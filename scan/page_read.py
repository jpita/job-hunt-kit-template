"""Read a public page in the signed-in Chrome profile."""
import chrome_bridge


class Unavailable(RuntimeError):
    """Chrome could not read the page."""


asked = 0  # pages this process asked Chrome for


def read(url):
    global asked
    asked += 1
    """Return body, links, resolved_url, page_title and http_status for a public URL."""
    try:
        chrome_bridge.ensure_pages()
        return chrome_bridge.read(url)
    except chrome_bridge.Unavailable as error:
        raise Unavailable(str(error)) from error


def keep():
    """Hold the Chrome session in the calling process. A page timeout then stops only the worker."""
    return chrome_bridge.keep_pages()


def close():
    chrome_bridge.stop_pages()
