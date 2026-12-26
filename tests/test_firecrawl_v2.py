"""Firecrawl removed /v1 in 2026 (410 ENDPOINT_REMOVED), which broke every Zillow,
Realtor and address lookup. These pin the v2 request and response shapes."""

import asyncio

import pytest

import config
import scrapers.property_search as ps

HERO = "https://cdn.realtor.ca/listings/highres/1.jpg"


def _capture(monkeypatch, response):
    calls = []

    async def fake_post(endpoint, body):
        calls.append((endpoint, body))
        return response

    async def fake_hero(url, metadata=None):
        return url

    monkeypatch.setattr(ps, "_firecrawl_post", fake_post)
    monkeypatch.setattr(ps, "resolved_hero", fake_hero)
    return calls


def _assert_v2_json_format(options):
    assert "jsonOptions" not in options          # v1 only
    (fmt,) = options["formats"]
    assert fmt["type"] == "json"
    assert fmt["prompt"] and fmt["schema"]["type"] == "object"


def test_default_base_url_is_v2():
    assert config.FIRECRAWL_BASE_URL.endswith("/v2")


def test_scrape_sends_v2_json_format(monkeypatch):
    calls = _capture(monkeypatch, {"data": {"json": {"bedrooms": 3, "hero_image_url": HERO}}})
    result = asyncio.run(ps.scrape_listing_url("https://www.realtor.ca/real-estate/1/x"))
    endpoint, body = calls[0]
    assert endpoint == "/scrape"
    _assert_v2_json_format(body)
    assert result["bedrooms"] == 3


def test_address_search_sends_v2_json_format(monkeypatch):
    calls = _capture(monkeypatch, {"data": {"web": []}})
    assert asyncio.run(ps.search_for_property("1 Main St, Sun Peaks, BC")) is None
    assert calls[0][0] == "/search"
    _assert_v2_json_format(calls[0][1]["scrapeOptions"])


def test_hero_search_reads_v2_web_rows(monkeypatch):
    calls = _capture(monkeypatch, {"data": {"web": [{"json": {"hero_image_url": HERO}}]}})
    assert asyncio.run(ps.search_hero_image("1 Main St")) == HERO
    _assert_v2_json_format(calls[0][1]["scrapeOptions"])


@pytest.mark.parametrize("data, rows", [
    ({"data": {"web": [{"url": "a"}, None, "x"]}}, [{"url": "a"}]),
    ({"data": {"images": []}}, []),
    ({"data": {"web": None}}, []),
    ({"data": [{"url": "a"}]}, [{"url": "a"}]),
    ({}, []),
])
def test_result_rows(data, rows):
    assert ps._result_rows(data) == rows
