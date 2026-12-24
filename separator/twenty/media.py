"""Fetch Twenty attachments without leaving the connected Twenty origin."""

from urllib.parse import urljoin, urlsplit

import requests


def validate_attachment_url(url, origin):
    try:
        parsed = urlsplit(url)
        expected = urlsplit(origin)
        valid = (
            parsed.scheme == expected.scheme
            and parsed.hostname == expected.hostname
            and parsed.port == expected.port
            and not parsed.username
            and not parsed.password
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("File URL must use the Twenty origin")


def get_attachment(url, origin, *, timeout, stream=False):
    for _ in range(6):
        validate_attachment_url(url, origin)
        response = requests.get(url, timeout=timeout, stream=stream, allow_redirects=False)
        if not response.is_redirect:
            return response
        location = response.headers.get("Location")
        response.close()
        if not location:
            raise ValueError("Attachment redirect has no location")
        url = urljoin(url, location)
    raise ValueError("Too many attachment redirects")
