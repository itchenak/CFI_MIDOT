import json
import logging
from pathlib import Path
from typing import Iterator, Union

import scrapy
from scrapy.exceptions import CloseSpider

from scrapers.cfi_midot_scrapy.items import NgoInfo
from scrapers.cfi_midot_scrapy.items_loaders import (
    RESOURCE_NAME_TO_METHOD_NAME,
    load_ngo_info,
)

logger = logging.getLogger(__name__)

HEADERS = {
    "X-User-Agent": "Visualforce-Remoting",
    "Origin": "https://www.guidestar.org.il",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "X-Requested-With": "XMLHttpRequest",
}


class GuideStarProtocolError(ValueError):
    """The public GuideStar page or response no longer matches the contract."""


def generate_body_payload(resources: list[str], page_text: str, ngo_id: int) -> list[dict]:
    """Use the public page's current per-method Visualforce metadata.

    The site's own client prepends a language options object (Hebrew is null).
    Required context is provided by the page for each public method and is never
    hardcoded or logged. Fail closed if method arity/metadata changes.
    """
    marker = "RemotingProviderImpl("
    try:
        start = page_text.index(marker) + len(marker)
        provider, _ = json.JSONDecoder().raw_decode(page_text[start:])
        vid = provider["vf"]["vid"]
        methods = provider["actions"]["GSTAR_Ctrl"]["ms"]
        if not vid or not isinstance(methods, list):
            raise ValueError("Missing public remoting metadata")
        result = []
        for index, resource in enumerate(resources):
            name = RESOURCE_NAME_TO_METHOD_NAME[resource]
            matches = [m for m in methods if m.get("name") == name]
            if len(matches) != 1 or matches[0].get("len") != 2:
                raise ValueError(f"Unexpected method signature: {name}")
            descriptor = matches[0]
            ctx = {key: descriptor[key] for key in ("csrf", "ns", "ver", "authorization")}
            if not ctx["csrf"] or not ctx["authorization"] or not ctx["ver"]:
                raise ValueError(f"Incomplete context for {name}")
            ctx["vid"] = vid
            result.append({
                "action": "GSTAR_Ctrl", "method": name, "type": "rpc",
                "tid": 3 + index, "ctx": ctx, "data": [{"lang": None}, ngo_id],
            })
        return result
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        # Do not include the raw provider metadata or its tokens in logs.
        raise GuideStarProtocolError("Invalid public remoting method metadata") from None


def validate_response(resources: list[str], response_data: object) -> bool:
    """Distinguish a protocol error from a legitimate no-data result."""
    expected = {RESOURCE_NAME_TO_METHOD_NAME[r] for r in resources}
    if not isinstance(response_data, list) or len(response_data) != len(expected):
        raise GuideStarProtocolError("Unexpected number/type of remoting results")
    methods = set()
    success = True
    for resource in response_data:
        if not isinstance(resource, dict) or resource.get("statusCode") != 200:
            raise GuideStarProtocolError("Remoting returned an application-level error")
        method = resource.get("method")
        if method not in expected or method in methods:
            raise GuideStarProtocolError("Missing or duplicate remoting method result")
        methods.add(method)
        result = resource.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("success"), bool):
            raise GuideStarProtocolError("Missing remoting result success flag")
        if result["success"] and "result" not in result:
            raise GuideStarProtocolError("Missing remoting result payload")
        success = success and result["success"]
    return success


def _parse_ngo_ids(ngo_ids: Union[list[int], str]) -> list[int]:
    values = ngo_ids.split(",") if isinstance(ngo_ids, str) else ngo_ids
    result = list(dict.fromkeys(map(int, values)))
    if not result:
        raise ValueError("No NGO IDs provided")
    return result


class GuideStarSpider(scrapy.Spider):
    name = "guidestar"
    ngo_xml_data_url = "https://www.guidestar.org.il/apexremote"
    resources = ["general_info", "financial_info"]
    max_consecutive_protocol_errors = 5
    max_probe_requests = 5

    def __init__(self, ngo_ids: Union[list[int], str], output_dir=None, **kwargs):
        super().__init__(**kwargs)
        self.ngo_ids = _parse_ngo_ids(ngo_ids)
        self.output_dir = Path(output_dir) if output_dir else None
        self.consecutive_protocol_errors = 0
        self.probe_attempts = 0

    async def start(self):
        first = self.ngo_ids[0]
        self.helper_url = f"https://www.guidestar.org.il/organization/{first}"
        yield scrapy.Request(
            url=self.helper_url, callback=self.scrape_xml_data,
            errback=self.request_failed, meta={"ngo_id": first, "probe": True},
        )

    def scrape_xml_data(self, helper_page_response) -> Iterator[scrapy.Request]:
        try:
            # Build and validate one request only before scheduling the full crawl.
            self.payload_template = generate_body_payload(
                self.resources, helper_page_response.text, self.ngo_ids[0]
            )
        except GuideStarProtocolError as exc:
            self._protocol_failure(helper_page_response.meta, str(exc))
            return
        yield self._ngo_request(self.ngo_ids[0], probe=True)

    def _ngo_request(self, ngo_id: int, *, probe: bool = False) -> scrapy.Request:
        # Independent body and meta for every scheduled NGO; no shared mutation.
        payload = [
            {**resource, "data": [{"lang": None}, ngo_id]}
            for resource in self.payload_template
        ]
        return scrapy.Request(
            url=self.ngo_xml_data_url, method="POST", body=json.dumps(payload),
            headers={**HEADERS, "Referer": self.helper_url},
            callback=self.parse, errback=self.request_failed,
            meta={"ngo_id": ngo_id, "probe": probe},
        )

    def _protocol_failure(self, meta, reason: str):
        self.crawler.stats.inc_value("guidestar/protocol_errors")
        self.consecutive_protocol_errors += 1
        logger.error("GuideStar request failed for NGO %s: %s", meta["ngo_id"], reason)
        if meta.get("probe") or self.consecutive_protocol_errors >= self.max_consecutive_protocol_errors:
            raise CloseSpider("guidestar_protocol_failure")

    def request_failed(self, failure):
        response = getattr(failure.value, "response", None)
        reason = f"HTTP {response.status}" if response is not None else type(failure.value).__name__
        if response is not None and response.status in (401, 403, 429):
            logger.error("GuideStar denied or rate-limited the request: %s", reason)
            raise CloseSpider("guidestar_access_or_rate_limit")
        self._protocol_failure(failure.request.meta, reason)

    def parse(self, response, **kwargs) -> Iterator[NgoInfo | dict | scrapy.Request]:
        ngo_id = response.meta["ngo_id"]
        try:
            response_data = response.json()
            usable = validate_response(self.resources, response_data)
            item = None
            if usable:
                values = {r["method"]: r["result"]["result"] for r in response_data}
                general = values[RESOURCE_NAME_TO_METHOD_NAME["general_info"]]
                finances = values[RESOURCE_NAME_TO_METHOD_NAME["financial_info"]]
                if not general or not finances:
                    item = {"ngo_id": ngo_id}
                elif not isinstance(general, dict) or not isinstance(finances, list):
                    raise GuideStarProtocolError("Unexpected NGO data payload type")
                else:
                    item = load_ngo_info(ngo_id, response_data)
        except (GuideStarProtocolError, ValueError, TypeError, KeyError, AttributeError) as exc:
            # Avoid logging raw response bodies or potentially sensitive auth metadata.
            reason = str(exc) if isinstance(exc, GuideStarProtocolError) else type(exc).__name__
            self._protocol_failure(response.meta, reason)
            return

        self.consecutive_protocol_errors = 0
        self.crawler.stats.inc_value("guidestar/valid_responses")
        if item is not None:
            yield item
        else:
            self.crawler.stats.inc_value("guidestar/no_data_responses")
        # Require at least one complete, qualifying item before fanout. Normal
        # no-data NGOs are expected, so try a bounded number of distinct probes.
        if response.meta.get("probe"):
            self.probe_attempts += 1
            if isinstance(item, NgoInfo) and item.general_info and item.financial_info:
                for next_id in self.ngo_ids[self.probe_attempts:]:
                    yield self._ngo_request(next_id)
            elif self.probe_attempts < min(self.max_probe_requests, len(self.ngo_ids)):
                yield self._ngo_request(self.ngo_ids[self.probe_attempts], probe=True)
            else:
                raise CloseSpider("guidestar_no_usable_probe_data")
