import httpx

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
    "Referer": "https://zakupki.gov.ru/",
    "Accept": "*/*",
}

async_client = httpx.AsyncClient(timeout=30)

async_client.headers.update(DEFAULT_HEADERS)
