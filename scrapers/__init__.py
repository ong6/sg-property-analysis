"""Scrapers package for property data collection."""

__all__ = [
    "PropertyGuruScraper",
    "CloudflareBlockedError",
    "PageParseError",
    "BrowserManager",
]


def __getattr__(name: str):
    if name in ("PropertyGuruScraper", "CloudflareBlockedError", "PageParseError"):
        from scrapers import propertyguru
        return getattr(propertyguru, name)
    if name == "BrowserManager":
        from scrapers import browser
        return browser.BrowserManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
