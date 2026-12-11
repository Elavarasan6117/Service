"""Fetch a spreadsheet from a shared link (Google Sheets, OneDrive, SharePoint).

Only links that anyone can open without signing in are supported. Private files
need an authenticated connection, which is not set up here. For those the
response tells the Admin to change the sharing setting or upload the file.

Safety rules
  * HTTPS only.
  * Only allow-listed hosts. Every redirect is checked against the same list.
  * Size limit and timeout apply to the download.
  * Sign-in pages (HTML) are refused rather than parsed.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from app.core.config import settings
from app.core.errors import ValidationError

FETCH_TIMEOUT_SECONDS = 20.0
MAX_REDIRECTS = 5

EXACT_HOSTS = {
    "docs.google.com",
    "drive.google.com",
    "onedrive.live.com",
    "1drv.ms",
    "api.onedrive.com",
}
# Google serves exported and downloaded files from its content host
# (for example doc-0g-2g-sheets.googleusercontent.com), so redirects to it are allowed.
SUFFIX_HOSTS = (".sharepoint.com", ".googleusercontent.com")

SHARING_HELP = (
    "This link cannot be opened without signing in. In Google Sheets or OneDrive, "
    "set sharing to 'Anyone with the link' and try again, or upload the file instead."
)


def _host_allowed(host: str) -> bool:
    host = host.lower()
    return host in EXACT_HOSTS or any(host.endswith(s) for s in SUFFIX_HOSTS)


def _check_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValidationError("The link must start with https://")
    if not _host_allowed(parsed.hostname):
        raise ValidationError(
            "Only Google Sheets, OneDrive and SharePoint links are supported."
        )
    return url.strip()


def _with_download_flag(url: str) -> str:
    """Ask OneDrive/SharePoint for the file itself rather than its viewer page."""
    parsed = urlparse(url)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "download"]
    query.append(("download", "1"))
    return urlunparse(parsed._replace(query=urlencode(query)))


def _shares_api_url(url: str) -> str:
    # Documented OneDrive shares API: the share link is encoded as an opaque token.
    token = "u!" + base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")
    return f"https://api.onedrive.com/v1.0/shares/{token}/root/content"


def candidate_urls(url: str) -> list[str]:
    """Download URLs to try, in order. The first one that returns a spreadsheet wins."""
    url = _check_url(url)
    host = (urlparse(url).hostname or "").lower()

    if host == "docs.google.com":
        match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url)
        if not match:
            raise ValidationError("This Google link is not a spreadsheet link.")
        return [f"https://docs.google.com/spreadsheets/d/{match.group(1)}/export?format=xlsx"]

    if host == "drive.google.com":
        match = re.search(r"/file/d/([A-Za-z0-9_-]+)", url) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", url)
        if not match:
            raise ValidationError("This Google Drive link does not point to a file.")
        return [f"https://drive.google.com/uc?export=download&id={match.group(1)}"]

    if host == "api.onedrive.com":
        return [url]

    # OneDrive and SharePoint share links. The file's own URL with download=1
    # works for anyone-with-link files; the shares API is the fallback.
    return [_with_download_flag(url), _shares_api_url(url)]


def download_url_for(url: str) -> str:
    """The first download URL for a link (kept for callers that need one URL)."""
    return candidate_urls(url)[0]


async def _download_one(client: httpx.AsyncClient, start: str) -> bytes:
    """Download one candidate URL, following only allow-listed redirects."""
    limit = settings.CRM_IMPORT_MAX_BYTES
    current = start
    for _ in range(MAX_REDIRECTS + 1):
        async with client.stream("GET", current, headers={"User-Agent": "ServiceContacts/1.0"}) as response:
            if response.is_redirect:
                location = response.headers.get("location", "")
                current = _check_url(str(httpx.URL(current).join(location)))
                continue
            if response.status_code in (400, 401, 403):
                raise ValidationError(SHARING_HELP)
            if response.status_code == 404:
                raise ValidationError("The file was not found at this link.")
            if response.status_code >= 400:
                raise ValidationError(
                    f"The link could not be downloaded (status {response.status_code})."
                )
            content_type = response.headers.get("content-type", "").lower()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValidationError(
                        f"The file is larger than {limit // (1024 * 1024)} MB."
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if "text/html" in content_type or data[:200].lstrip().lower().startswith(
                (b"<!doctype", b"<html")
            ):
                raise ValidationError(SHARING_HELP)
            return data
    raise ValidationError("The link redirected too many times.")


async def fetch_bytes(url: str) -> bytes:
    """Download the file. Tries each candidate URL in turn and reports the last failure."""
    candidates = candidate_urls(url)
    last_error: ValidationError | None = None
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
        for candidate in candidates:
            try:
                return await _download_one(client, candidate)
            except ValidationError as exc:
                last_error = exc
            except httpx.HTTPError:
                # DNS failure, refused connection, timeout: report it as a normal error
                # rather than letting the request fail with a server error.
                last_error = ValidationError(
                    "The link could not be reached right now. Check the link and try again."
                )
    assert last_error is not None
    raise last_error
