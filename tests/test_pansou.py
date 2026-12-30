from __future__ import annotations

import json

import httpx
import pytest

from cinebridge.pansou import PansouSource


def test_pansou_merged_quark_results():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        assert request.headers.get("Authorization") == "Bearer token-1"
        body = json.loads(request.content)
        assert body["cloud_types"] == ["quark"]
        return httpx.Response(
            200,
            json={
                "merged_by_type": {
                    "quark": [
                        {
                            "url": "https://pan.quark.cn/s/abc123",
                            "password": "pwd1",
                            "note": "沙丘2.2024.2160p.HDR.中字",
                            "source": "plugin:test",
                        }
                    ]
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = PansouSource({"url": "http://pansou:8888", "token": "token-1"}, http=client)
    items = source.search("沙丘2")
    assert len(items) == 1
    item = items[0]
    assert item["provider"] == "quark"
    assert item["share_url"] == "https://pan.quark.cn/s/abc123?pwd=pwd1"
    assert item["resolution"] == 2160
    assert item["title"]
    assert source.resolve_target(item)["share_url"] == item["share_url"]


def test_pansou_unwraps_data_envelope():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "success",
                "data": {
                    "total": 1,
                    "merged_by_type": {
                        "quark": [
                            {
                                "url": "https://pan.quark.cn/s/envelope123",
                                "password": "",
                                "note": "蜘蛛侠：英雄远征 4K",
                                "source": "plugin:test",
                            }
                        ]
                    },
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = PansouSource({"url": "http://pansou:8888"}, http=client)
    items = source.search("蜘蛛侠")
    assert len(items) == 1
    assert items[0]["share_url"] == "https://pan.quark.cn/s/envelope123"
    assert items[0]["provider"] == "quark"


def test_pansou_error_envelope():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 500, "message": "upstream failed"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = PansouSource({"url": "http://pansou:8888"}, http=client)
    with pytest.raises(ValueError, match="PanSou 搜索失败"):
        source.search("蜘蛛侠")


def test_pansou_falls_back_to_results_links():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "流浪地球",
                        "links": [
                            {
                                "type": "quark",
                                "url": "https://pan.quark.cn/s/xyz",
                                "password": "",
                                "work_title": "流浪地球",
                            }
                        ],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = PansouSource({"url": "http://pansou:8888"}, http=client)
    items = source.search("流浪地球")
    assert len(items) == 1
    assert items[0]["share_url"] == "https://pan.quark.cn/s/xyz"
