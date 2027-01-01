"""Regression tests for the January 2027 public remoting contract and scrape gates."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scrapy.exceptions import CloseSpider
from scrapy.http import HtmlResponse, TextResponse, Request
from scrapy.statscollectors import MemoryStatsCollector
from scrapy.settings import Settings
from scrape import ALL_EXPORTS, scrape_to_directory, validate_scrape_outputs
from scrapers.cfi_midot_scrapy.items import NgoInfo, NgoGeneralInfo, NgoFinanceInfo
from scrapers.cfi_midot_scrapy.spiders.guide_star_spider import (
    GuideStarSpider, GuideStarProtocolError, generate_body_payload, validate_response,
)

RESOURCES = ["general_info", "financial_info"]
METHODS = ["getMalkarDetails", "getMalkarFinances"]


def helper_page(arity=2, version=58.0):
    metadata = {
        "vf": {"vid": "synthetic-page-id"},
        "actions": {"GSTAR_Ctrl": {"ms": [
            {"name": name, "len": arity, "ns": "", "ver": version,
             "csrf": f"synthetic-{i}", "authorization": f"synthetic-auth-{i}"}
            for i, name in enumerate(METHODS)
        ]}},
    }
    return "<script>new $VFRM.RemotingProviderImpl(" + json.dumps(metadata) + ");</script>"


def response_data(success=True):
    return [
        {"statusCode": 200, "method": name, "result": {"success": success, "result": None}}
        for name in METHODS
    ]


def write_exports(directory, ids=(101,102)):
    directory.mkdir(parents=True, exist_ok=True)
    cols = {
        "NgoFinanceInfo.csv": ["ngo_id", "report_year"],
        "NgoGeneralInfo.csv": ["ngo_id", "ngo_name"],
        "NgoProperManagement.csv": ["ngo_id", "ngo_name", "has_proper_management"],
    }
    for name, fields in cols.items():
        with (directory / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(fields)
            for ngo_id in ids:
                w.writerow([ngo_id, 2025] if name == "NgoFinanceInfo.csv" else ([ngo_id, "Synthetic"] if name == "NgoGeneralInfo.csv" else [ngo_id, "Synthetic", True]))
    for name in ALL_EXPORTS[3:]:
        (directory / name).touch()


def stats(n):
    return {"finish_reason": "finished", "guidestar/valid_responses": n}


class ContractTests(unittest.TestCase):
    def test_contract_uses_method_specific_current_metadata_and_language_argument(self):
        calls = generate_body_payload(RESOURCES, helper_page(version=61.0), 101)
        self.assertEqual([x["method"] for x in calls], METHODS)
        self.assertEqual([x["ctx"]["ver"] for x in calls], [61.0,61.0])
        self.assertEqual([x["ctx"]["csrf"] for x in calls], ["synthetic-0","synthetic-1"])
        self.assertEqual([x["ctx"]["authorization"] for x in calls], ["synthetic-auth-0","synthetic-auth-1"])
        self.assertTrue(all(x["data"] == [{"lang": None},101] for x in calls))

    def test_old_signature_or_missing_context_fails_closed(self):
        for page in ("", helper_page(arity=1), helper_page().replace("authorization","not_auth")):
            with self.subTest(page=page[:40]):
                with self.assertRaises(GuideStarProtocolError):
                    generate_body_payload(RESOURCES,page,101)

    def test_old_http200_exception_and_malformed_or_duplicate_methods(self):
        bad = [[{"statusCode":400,"type":"exception","message":"Method not found"}],
               {"error":"invalid"}, [response_data()[0]]*2, response_data()[:1]]
        for response in bad:
            with self.subTest(response=response), self.assertRaises(GuideStarProtocolError):
                validate_response(RESOURCES,response)

    def test_no_data_is_different_from_protocol_error(self):
        self.assertTrue(validate_response(RESOURCES,response_data()))
        self.assertFalse(validate_response(RESOURCES,response_data(False)))

    def test_initial_probe_before_fanout_and_no_shared_mutable_payload(self):
        spider = GuideStarSpider([101,102,103])
        spider.helper_url="https://www.guidestar.org.il/organization/101"
        spider.crawler = SimpleNamespace(stats=MemoryStatsCollector(SimpleNamespace(settings=Settings())))
        helper_req = Request(spider.helper_url, meta={"ngo_id":101,"probe":True})
        helper = HtmlResponse(spider.helper_url,body=helper_page().encode(),encoding="utf-8",request=helper_req)
        probe, = list(spider.scrape_xml_data(helper))
        self.assertTrue(probe.meta["probe"])
        bad = TextResponse(probe.url,body=b'[{"statusCode":400,"type":"exception"}]',encoding="utf-8",request=probe)
        with self.assertRaises(CloseSpider):
            list(spider.parse(bad))
        spider.consecutive_protocol_errors=0
        good = TextResponse(probe.url,body=json.dumps(response_data(False)).encode(),encoding="utf-8",request=probe)
        second, = list(spider.parse(good))
        self.assertTrue(second.meta["probe"])
        self.assertEqual(second.meta["ngo_id"],102)
        item = NgoInfo(ngo_id=102,general_info=NgoGeneralInfo(ngo_id=102,ngo_name="Synthetic",has_proper_management=True),
                       financial_info=[NgoFinanceInfo(ngo_id=102,report_year=2025,donations_from_israel=200000)])
        payload = response_data()
        payload[0]["result"]["result"] = {"Name":"Synthetic"}
        payload[1]["result"]["result"] = [{"Year":2025}]
        good2 = TextResponse(second.url,body=json.dumps(payload).encode(),encoding="utf-8",request=second)
        with patch("scrapers.cfi_midot_scrapy.spiders.guide_star_spider.load_ngo_info",return_value=item):
            result, remaining = list(spider.parse(good2))
        self.assertIs(result,item)
        self.assertEqual(remaining.meta["ngo_id"],103)
        self.assertFalse(remaining.meta["probe"])
        self.assertEqual(json.loads(remaining.body)[0]["data"][1],103)
        self.assertEqual(json.loads(probe.body)[0]["data"][1],101)

    def test_all_no_data_probes_stop_without_scheduling_full_crawl(self):
        spider = GuideStarSpider([101,102,103,104,105,106])
        spider.helper_url="https://www.guidestar.org.il/organization/101"
        spider.crawler=SimpleNamespace(stats=MemoryStatsCollector(SimpleNamespace(settings=Settings())))
        helper_req=Request(spider.helper_url,meta={"ngo_id":101,"probe":True})
        helper=HtmlResponse(spider.helper_url,body=helper_page().encode(),encoding="utf-8",request=helper_req)
        probe,=list(spider.scrape_xml_data(helper))
        for i in range(4):
            no_data=TextResponse(probe.url,body=json.dumps(response_data(False)).encode(),encoding="utf-8",request=probe)
            probe,=list(spider.parse(no_data))
            self.assertTrue(probe.meta["probe"])
            self.assertEqual(probe.meta["ngo_id"],102+i)
        no_data=TextResponse(probe.url,body=json.dumps(response_data(False)).encode(),encoding="utf-8",request=probe)
        with self.assertRaises(CloseSpider):
            list(spider.parse(no_data))

    def test_access_denial_and_rate_limit_stop_immediately(self):
        spider=GuideStarSpider([101,102])
        spider.crawler=SimpleNamespace(stats=MemoryStatsCollector(SimpleNamespace(settings=Settings())))
        for status in (401,403,429):
            failure=SimpleNamespace(value=SimpleNamespace(response=SimpleNamespace(status=status)),
                                    request=SimpleNamespace(meta={"ngo_id":102}))
            with self.subTest(status=status),self.assertRaises(CloseSpider):
                spider.request_failed(failure)

    def test_five_consecutive_protocol_errors_stop_the_spider(self):
        spider=GuideStarSpider([101,102])
        spider.crawler=SimpleNamespace(stats=MemoryStatsCollector(SimpleNamespace(settings=Settings())))
        for _ in range(4):
            spider._protocol_failure({"ngo_id":102},"unexpected shape")
        with self.assertRaises(CloseSpider):
            spider._protocol_failure({"ngo_id":102},"unexpected shape")


class GateTests(unittest.TestCase):
    def test_valid_outputs_pass_and_empty_data_does_not(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            write_exports(p)
            self.assertEqual(validate_scrape_outputs(p,stats(2),2)["NgoProperManagement.csv"],2)
            write_exports(p,ids=())
            with self.assertRaisesRegex(RuntimeError,"no data rows"):
                validate_scrape_outputs(p,stats(2),2)

    def test_reported_success_with_no_requests_or_incomplete_or_errors_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            write_exports(p)
            for bad in [stats(0), stats(1), {"finish_reason":"guidestar_protocol_failure"},
                        {"finish_reason":"finished","guidestar/valid_responses":1,"guidestar/protocol_errors":1},
                        {**stats(2),"item_error_count":1}]:
                with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                    validate_scrape_outputs(p,bad,2)
            with self.assertRaisesRegex(RuntimeError,"coverage below"):
                validate_scrape_outputs(p,stats(2),2,3)

    def test_bad_scrape_preserves_previous_output_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            write_exports(p)
            previous={name:(p/name).read_bytes() for name in ALL_EXPORTS}
            def empty(ids,out):
                write_exports(out,ids=())
                return stats(len(ids))
            with patch("scrape.scrape_ngo_finance",side_effect=empty):
                with self.assertRaises(RuntimeError):
                    scrape_to_directory([101,102],p,full_run=False)
            self.assertEqual(previous,{name:(p/name).read_bytes() for name in ALL_EXPORTS})

    def test_full_run_uses_previous_coverage_and_prioritizes_known_ids(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            write_exports(p,ids=(101,102,103,104,105))
            previous=(p/"NgoProperManagement.csv").read_bytes()
            def partial(ids,out):
                self.assertEqual(ids[:5],[101,102,103,104,105])
                write_exports(out,ids=(101,102,103))
                return stats(len(ids))
            with patch("scrape.scrape_ngo_finance",side_effect=partial):
                with self.assertRaisesRegex(RuntimeError,"coverage below"):
                    scrape_to_directory([99,101,102,103,104,105],p)
            self.assertEqual(previous,(p/"NgoProperManagement.csv").read_bytes())

    def test_valid_scrape_replaces_outputs_after_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            write_exports(p,ids=(101,102))
            def good(ids,out):
                write_exports(out,ids=(201,202))
                return stats(len(ids))
            with patch("scrape.scrape_ngo_finance",side_effect=good):
                result=scrape_to_directory([201,202],p,full_run=False)
            self.assertEqual(result["NgoProperManagement.csv"],2)
            self.assertIn("201",(p/"NgoProperManagement.csv").read_text())
            self.assertNotIn("101",(p/"NgoProperManagement.csv").read_text())

if __name__ == "__main__":
    unittest.main()
