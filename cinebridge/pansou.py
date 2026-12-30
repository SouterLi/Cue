"""PanSou-backed search source for Quark share links."""

from __future__ import annotations

import json
import re

import httpx

from .connectors import parse_release, pooled_client
from .quark import parse_share_url, with_passcode


def _parse_size(value: str) -> int:
    match = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|T|G|M)(?![A-Za-z])", value or "", re.I)
    if not match:
        return 0
    number = float(match.group(1))
    unit = match.group(2).upper()
    if unit.startswith("T"):
        return int(number * 1024**4)
    if unit.startswith("G"):
        return int(number * 1024**3)
    return int(number * 1024**2)


class PansouSource:
    """Queries a self-hosted PanSou instance and returns Quark share resources."""

    def __init__(self, config: dict, http=None):
        self.config = dict(config or {})
        self.http = http or pooled_client()

    def close(self):
        if hasattr(self.http, "close"):
            self.http.close()

    def _search_payload(self, query: str) -> dict:
        url = str(self.config.get("url") or "").rstrip("/")
        if not url:
            raise ValueError("PanSou 地址未配置")
        headers = {"Accept": "application/json, text/plain, */*"}
        token = str(self.config.get("token") or "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            resp = self.http.post(
                url + "/api/search",
                json={"kw": query, "cloud_types": ["quark"], "res": "merge"},
                headers=headers,
                timeout=40.0,
            )
            if resp.status_code == 401:
                raise ValueError("PanSou 访问令牌无效或已过期")
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError:
            raise ValueError("PanSou 搜索服务暂不可用，请检查容器地址与网络") from None
        except json.JSONDecodeError:
            raise ValueError("PanSou 返回格式异常，请检查服务版本") from None
        except ValueError:
            raise
        if not isinstance(data, dict):
            raise ValueError("PanSou 返回格式异常")
        code = data.get("code")
        if code not in (None, 0, "0", 200, "200"):
            message = str(data.get("message") or data.get("error") or "").strip()
            raise ValueError(f"PanSou 搜索失败：{message or code}")
        return data

    @staticmethod
    def _payload(data: dict) -> dict:
        nested = data.get("data")
        if isinstance(nested, dict):
            return nested
        return data

    @classmethod
    def _merged_items(cls, data: dict) -> list[dict]:
        merged = cls._payload(data).get("merged_by_type")
        if isinstance(merged, dict):
            items = merged.get("quark")
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
        return []

    @classmethod
    def _result_items(cls, data: dict) -> list[dict]:
        out: list[dict] = []
        for row in cls._payload(data).get("results") or []:
            if not isinstance(row, dict):
                continue
            for link in row.get("links") or []:
                if not isinstance(link, dict) or link.get("type") != "quark":
                    continue
                merged = dict(link)
                merged.setdefault("note", link.get("work_title") or row.get("title") or "")
                merged.setdefault("source", row.get("channel") or "")
                out.append(merged)
        return out

    def search(self, query: str) -> list[dict]:
        data = self._search_payload(query)
        raw_items = self._merged_items(data) or self._result_items(data)
        seen: set[str] = set()
        result: list[dict] = []
        for item in raw_items:
            share_url = str(item.get("url") or "").strip()
            if not share_url:
                continue
            password = str(item.get("password") or "").strip()
            try:
                parse_share_url(with_passcode(share_url, password))
            except ValueError:
                continue
            canonical = with_passcode(share_url, password)
            if canonical in seen:
                continue
            seen.add(canonical)
            note = str(item.get("note") or item.get("work_title") or item.get("title") or "").strip()
            parsed = parse_release(note) if note else {}
            title = str(parsed.get("title") or note or query).strip()
            if not title:
                continue
            result.append(
                {
                    "title": title,
                    "name": note or title,
                    "year": parsed.get("year"),
                    "resolution": int(parsed.get("resolution") or 0),
                    "size": _parse_size(note),
                    "format": "quark",
                    "provider": "quark",
                    "share_url": canonical,
                    "passcode": password,
                    "source": str(item.get("source") or ""),
                }
            )
            if len(result) >= 200:
                break
        return result

    def resolve_target(self, resource: dict) -> dict:
        return {
            "provider": "quark",
            "share_url": with_passcode(str(resource.get("share_url") or ""), str(resource.get("passcode") or "")),
        }

    def resolve(self, resource: dict) -> str:
        target = self.resolve_target(resource)
        return target["share_url"]
