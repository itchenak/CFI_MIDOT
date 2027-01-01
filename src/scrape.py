#!/usr/bin/env python3
"""Scrape NGO data and fail closed on incomplete or empty output."""
import csv
import logging
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from scrapers.api_interaction import download_registered_ngos_ids

logger = logging.getLogger(__name__)
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
REQUIRED_EXPORTS = {
    "NgoFinanceInfo.csv": {"ngo_id", "report_year"},
    "NgoGeneralInfo.csv": {"ngo_id", "ngo_name"},
    "NgoProperManagement.csv": {"ngo_id", "ngo_name", "has_proper_management"},
}
ALL_EXPORTS = (*REQUIRED_EXPORTS, "NgoTopRecipientsSalaries.csv", "filtered_ngos.csv")
MAX_PROTOCOL_ERROR_RATE = 0.01
# Existing successful runs exported roughly 20,500 IDs from ~76,500 registered IDs.
# The floor is deliberately conservative, not an assumption that all IDs qualify.
MIN_FULL_COVERAGE = 0.20
MIN_PREVIOUS_COVERAGE = 0.80


def scrape_ngo_finance(ngos_ids: list[int], output_dir: Path) -> dict:
    from scrapy.crawler import CrawlerProcess
    from scrapy.utils.project import get_project_settings
    from scrapers.cfi_midot_scrapy.spiders.guide_star_spider import GuideStarSpider

    process = CrawlerProcess(get_project_settings(), install_root_handler=False)
    crawler = process.create_crawler(GuideStarSpider)
    process.crawl(crawler, ngos_ids, output_dir=output_dir)
    process.start()
    if crawler.stats is None:
        raise RuntimeError("GuideStar crawler did not start")
    return crawler.stats.get_stats()


def _read_ids(path: Path, required_columns: set[str]) -> set[int]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not required_columns.issubset(reader.fieldnames or []):
            raise RuntimeError(f"Scrape export is missing required columns: {path.name}")
        ids = {int(row["ngo_id"]) for row in reader}
    if not ids:
        raise RuntimeError(f"Scrape export has no data rows: {path.name}")
    return ids


def validate_scrape_outputs(directory: Path, stats: dict, requested: int, minimum_ngos: int = 1) -> dict[str, int]:
    if stats.get("finish_reason") != "finished":
        raise RuntimeError(f"GuideStar scrape did not finish normally: {stats.get('finish_reason')}")
    valid = stats.get("guidestar/valid_responses", 0)
    errors = stats.get("guidestar/protocol_errors", 0)
    if valid + errors != requested or valid == 0:
        raise RuntimeError(f"GuideStar did not account for all requested NGOs: {valid} valid, {errors} errors, {requested} requested")
    if errors / requested > MAX_PROTOCOL_ERROR_RATE:
        raise RuntimeError(f"GuideStar unexpected response error rate too high: {errors}/{requested}")
    if stats.get("spider_exceptions/count", 0) or stats.get("item_error_count", 0):
        raise RuntimeError("GuideStar scrape encountered unhandled processing errors")
    ids = {name: _read_ids(directory / name, columns) for name, columns in REQUIRED_EXPORTS.items()}
    general = ids["NgoGeneralInfo.csv"]
    proper = ids["NgoProperManagement.csv"]
    if general != proper:
        raise RuntimeError("GuideStar general and proper-management exports disagree")
    if min(len(proper), len(ids["NgoFinanceInfo.csv"])) < minimum_ngos:
        raise RuntimeError(f"GuideStar coverage below safe minimum: {len(proper)} proper-management IDs, {len(ids['NgoFinanceInfo.csv'])} financial IDs; require {minimum_ngos}")
    for name in ALL_EXPORTS:
        if not (directory / name).is_file():
            raise RuntimeError(f"Expected scrape export missing: {name}")
    return {name: len(value) for name, value in ids.items()}


def scrape_to_directory(ngos_ids: list[int], data_dir: Path, *, full_run: bool = True) -> dict[str, int]:
    """Stage results and replace live local CSVs only after all checks pass.

    Small local tests use full_run=False and their own directory. The GitHub
    workflows always call run_scrape(), which uses the production coverage floor.
    """
    ngos_ids = list(dict.fromkeys(map(int, ngos_ids)))
    if not ngos_ids:
        raise RuntimeError("No registered NGO IDs received")
    data_dir.mkdir(parents=True, exist_ok=True)
    minimum_ngos = max(1, math.ceil(len(ngos_ids) * MIN_FULL_COVERAGE)) if full_run else 1
    prior = data_dir / "NgoProperManagement.csv"
    if full_run and prior.is_file() and prior.stat().st_size:
        previous_ids = _read_ids(prior, REQUIRED_EXPORTS[prior.name])
        minimum_ngos = max(minimum_ngos, math.ceil(len(previous_ids) * MIN_PREVIOUS_COVERAGE))
        # Prior successful IDs increase the chance a bounded preflight should
        # genuinely return usable data, rather than just a well-shaped no-data response.
        probe_ids = [ngo_id for ngo_id in ngos_ids if ngo_id in previous_ids][:5]
        probe_set = set(probe_ids)
        ngos_ids = probe_ids + [ngo_id for ngo_id in ngos_ids if ngo_id not in probe_set]
    elif full_run:
        # Spread the initial probes across the registry if no previous export exists.
        probe_ids = [ngos_ids[i * (len(ngos_ids) - 1) // 4] for i in range(5)]
        probe_ids = list(dict.fromkeys(probe_ids))
        probe_set = set(probe_ids)
        ngos_ids = probe_ids + [ngo_id for ngo_id in ngos_ids if ngo_id not in probe_set]

    with TemporaryDirectory(prefix=".scrape-", dir=data_dir) as tmp:
        staged = Path(tmp)
        stats = scrape_ngo_finance(ngos_ids, staged)
        counts = validate_scrape_outputs(staged, stats, len(ngos_ids), minimum_ngos)
        for name in ALL_EXPORTS:
            (staged / name).replace(data_dir / name)
    return counts


def run_scrape() -> None:
    logger.info("Downloading registered NGO IDs")
    ngos_ids = download_registered_ngos_ids()
    logger.info("Found %d registered NGO IDs", len(ngos_ids))
    counts = scrape_to_directory(ngos_ids, DATA_DIR)
    logger.info("Scraping completed successfully: %s", counts)


if __name__ == "__main__":
    handler = logging.StreamHandler()
    handler.setLevel(logging.INFO)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    run_scrape()
