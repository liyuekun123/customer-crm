"""Bounded public association-directory discovery provider."""
from __future__ import annotations
import prospect_public_source_crawler as C

PROVIDER_ID = "association_directory"
DEFAULT_LIMIT = C.DEFAULT_LIMIT
MAX_PAGES = C.MAX_DIRECTORY_PAGES
MAX_BYTES = C.MAX_BYTES
UA = C.UA


def discover(*, directory_urls: list[str], country: str, product_codes: list[str], limit: int=DEFAULT_LIMIT, fetcher=None) -> list[dict]:
    return C.crawl(
        directory_urls=directory_urls, country=country, product_codes=product_codes,
        provider_id=PROVIDER_ID, source_type="association_directory",
        limit=limit, fetcher=fetcher,
    )["rows"]
