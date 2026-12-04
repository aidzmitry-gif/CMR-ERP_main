"""Partition the CI suite by file and verify the combined collection."""

import argparse
import hashlib
import json
import zlib
from pathlib import Path

import pytest
from coverage import CoverageData

# Keep whole files together. The overrides balance observed file times in full CI runs.
FOUR_SHARD_FILE_ASSIGNMENTS = {
    "tests/accounting/test_financial_receipt_postgres.py": 1,
    "tests/accounting/test_zero_value_sale_postgres.py": 2,
    "tests/test_catalog_invoice_issuance.py": 1,
    "tests/test_deal_loss.py": 0,
    "tests/test_invoice_issuance.py": 2,
    "tests/test_invoice_physical_shipments.py": 3,
    "tests/test_no_stock_source_contract.py": 1,
    "tests/test_office_shipping_associations.py": 2,
    "tests/test_sales_contract.py": 0,
    "tests/test_wms_organization.py": 3,
}


def collection_digest(node_ids):
    payload = json.dumps(sorted(node_ids), separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def pytest_addoption(parser):
    parser.addoption("--backend-shard", nargs=2, type=int, metavar=("INDEX", "COUNT"))
    parser.addoption("--backend-shard-manifest", type=Path)


def _shard_for(node_id, count):
    path = node_id.split("::", 1)[0]
    if count == 4 and path in FOUR_SHARD_FILE_ASSIGNMENTS:
        return FOUR_SHARD_FILE_ASSIGNMENTS[path]
    return zlib.crc32(path.encode()) % count


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--backend-shard")
    manifest = config.getoption("--backend-shard-manifest")
    if shard is None or manifest is None:
        raise pytest.UsageError("Supply a valid backend shard and manifest destination")
    index, count = shard
    if not 0 <= index < count:
        raise pytest.UsageError("Supply a valid backend shard and manifest destination")

    selected, deselected = [], []
    for item in items:
        if _shard_for(item.nodeid, count) == index:
            selected.append(item)
        else:
            deselected.append(item)

    manifest.write_text(json.dumps({
        "index": index,
        "count": count,
        "full_size": len(items),
        "full_digest": collection_digest(item.nodeid for item in items),
        "selected": [item.nodeid for item in selected],
    }), encoding="utf-8")
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected


def verify_manifests(directory, count):
    if count < 1:
        raise ValueError("Backend shard count must be positive")
    manifests = sorted(directory.glob("*/manifest.json"))
    if len(manifests) != count:
        raise ValueError(f"Expected {count} backend manifests, found {len(manifests)}")

    selections = {}
    full_sizes, full_digests = set(), set()
    for manifest in manifests:
        row = json.loads(manifest.read_text(encoding="utf-8"))
        index, selected = row["index"], row["selected"]
        if (row["count"] != count or index not in range(count) or index in selections
                or manifest.parent.name != f"backend-shard-{index}"):
            raise ValueError("Backend shard index or count differs")
        coverage = CoverageData(basename=str(manifest.parent / f"coverage-data.{index}"))
        coverage.read()
        if not coverage.has_arcs() or not coverage.measured_files():
            raise ValueError(f"Backend shard {index} has no branch coverage data")
        if not selected or any(_shard_for(node_id, count) != index for node_id in selected):
            raise ValueError(f"Backend shard {index} has an invalid selection")
        selections[index] = selected
        full_sizes.add(row["full_size"])
        full_digests.add(row["full_digest"])

    combined = [node_id for selected in selections.values() for node_id in selected]
    if len(combined) != len(set(combined)):
        raise ValueError("A backend test was selected more than once")
    if full_sizes != {len(combined)} or full_digests != {collection_digest(combined)}:
        raise ValueError("Backend shards do not cover the full test collection")
    return [len(selections[index]) for index in range(count)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify backend CI shard manifests")
    parser.add_argument("directory", type=Path)
    parser.add_argument("count", type=int)
    args = parser.parse_args()
    sizes = verify_manifests(args.directory, args.count)
    print(f"Verified {sum(sizes)} unique backend cases across {len(sizes)} shards: {sizes}")
