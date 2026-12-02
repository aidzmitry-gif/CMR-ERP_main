"""Merge measured browser requests into the same server coverage scope."""

import sys
from pathlib import Path
from xml.etree import ElementTree

from coverage import Coverage, CoverageData


def report_scope(report: ElementTree.Element) -> dict:
    return {
        entry.attrib["filename"]: tuple(
            (line.attrib["number"], line.get("condition-coverage", "(0/0)").split("/")[-1])
            for line in entry.findall("./lines/line")
        )
        for entry in report.findall(".//class")
    }


def measured_arcs(data: CoverageData, root: Path) -> dict[Path, set[tuple[int, int]]]:
    records: dict[Path, set[tuple[int, int]]] = {}
    for file in data.measured_files():
        if arcs := data.arcs(file):
            records.setdefault((root / file).resolve(), set()).update(arcs)
    return records


def browser_data(evidence: Path, database: str, root: Path, source: set[str]) -> CoverageData:
    path = evidence / f"coverage-data.{database}"
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Missing browser coverage for {database}")
    data = CoverageData(basename=str(path))
    data.read()
    if not data.has_arcs() or data.measured_contexts() != {f"playwright-{database}"}:
        raise ValueError(f"Invalid browser coverage data for {database}")
    for file in data.measured_files():
        tracked = (root / file).resolve().relative_to(root)
        if tracked.parts[0] not in source or tracked.suffix != ".py" or not (root / tracked).is_file():
            raise ValueError(f"Browser coverage outside the backend source scope: {file}")
    return data


def merge_browser_coverage(evidence: Path, report: Path) -> None:
    root = Path.cwd().resolve()
    coverage = Coverage(config_file=str(root / "pyproject.toml"))
    browser = {
        f"playwright-{database}": browser_data(evidence, database, root, set(coverage.config.source))
        for database in ("sqlite", "postgres")
    }
    pytest_report = ElementTree.parse(report).getroot()
    coverage.load()
    coverage.combine(
        data_paths=[data.data_filename() for data in browser.values()], strict=True, keep=True,
    )
    merged = coverage.get_data()
    for context, data in browser.items():
        expected = measured_arcs(data, root)
        merged.set_query_context(context)
        if not expected or measured_arcs(merged, root) != expected:
            raise ValueError(f"Browser coverage was empty or changed during merge: {context}")
    merged.set_query_contexts(None)
    merged_report = report.with_name(report.stem + "-with-e2e.xml")
    coverage.xml_report(outfile=str(merged_report))
    combined_report = ElementTree.parse(merged_report).getroot()
    if report_scope(pytest_report) != report_scope(combined_report):
        raise ValueError("Browser evidence changed the server coverage denominator")
    coverage.save()
    merged_report.replace(report)
    lines = int(combined_report.attrib["lines-covered"]) - int(pytest_report.attrib["lines-covered"])
    branches = int(combined_report.attrib["branches-covered"]) - int(
        pytest_report.attrib["branches-covered"]
    )
    print(f"Existing browser scenarios added {lines} lines and {branches} branch outcomes")


if __name__ == "__main__":
    merge_browser_coverage(Path(sys.argv[1]), Path(sys.argv[2]))
