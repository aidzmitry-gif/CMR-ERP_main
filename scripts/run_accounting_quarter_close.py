"""Run the ERP quarter-close acceptance test against a private PostgreSQL cluster."""

import argparse
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

FIXTURE = "tests/accounting/test_quarter_closing_commands.py"
TEST_NAME = "test_pg_bdr_quarter_matches_months_and_freezes_approved_version"
TEST = f"{FIXTURE}::{TEST_NAME}"
CASES = {"on-start", "inside-quarter"}
HOST = "127.0.0.1"
USER = "crmfin_local"
DATABASE = "accounting_test"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_environment(root: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("AIOS_", "PG", "PYTEST_", "ACCOUNTING_TEST_", "PYTHON"))
    }
    env.update(
        PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONPATH=str(root),
        AIOS_ENVIRONMENT="dev", AIOS_DISABLE_ASYNC_WRITERS="1", CATALOG_PG_ISOLATED="1",
    )
    return env


def verify_pytest(report: Path) -> None:
    expected = {f"{TEST_NAME}[{case}]" for case in CASES}
    suite, = ET.parse(report).getroot().findall("testsuite")
    tests = suite.findall("testcase")
    if (len(tests) != len(expected) or {test.get("name") for test in tests} != expected
            or suite.get("tests") != str(len(expected))
            or any(suite.get(key) != "0" for key in ("failures", "errors", "skipped"))
            or any(test.get("classname") != "tests.accounting.test_quarter_closing_commands"
                   or any(child.tag in {"failure", "error", "skipped"} for child in test) for test in tests)):
        raise RuntimeError("Both original quarter-close variants must pass without skips or expected failures")
    for name in sorted(expected):
        print(f"PYTEST PASS {FIXTURE}::{name}", flush=True)


def run_postgres(root: Path, bin_dir: Path, env: dict[str, str]) -> None:
    suffix = ".exe" if os.name == "nt" else ""
    binaries = {name: bin_dir / (name + suffix) for name in ("initdb", "pg_ctl", "createdb", "psql")}
    for binary in binaries.values():
        if not binary.is_file():
            raise FileNotFoundError(binary)

    def pg(name: str, *args: str, timeout: int = 15, capture_output: bool = False) -> str:
        result = subprocess.run(
            [str(binaries[name]), *args], cwd=root, env=env, check=True,
            timeout=timeout, capture_output=capture_output, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip() if capture_output else ""

    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    cluster = Path(tempfile.mkdtemp(prefix="erp-quarter-pg-", dir=temp_root)).resolve(strict=True)
    data = cluster / "data"
    pid = data / "postmaster.pid"
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = str(probe.getsockname()[1])
    address = ("-h", HOST, "-p", port, "-U", USER)
    options = f"-p {port} -h {HOST}"
    if os.name != "nt":
        options += " -c unix_socket_directories="

    def query(database: str, sql: str) -> str:
        return pg("psql", *address, "-X", "-d", database, "-Atqc", sql, capture_output=True)

    def verify_identity(database: str) -> None:
        identity = query(
            database,
            "select current_database(), current_user, host(inet_server_addr()), "
            "inet_server_port(), current_setting('data_directory')",
        ).split("|")
        if (len(identity) != 5 or identity[:4] != [database, USER, HOST, port]
                or Path(identity[4]).resolve(strict=True) != data):
            raise RuntimeError("PostgreSQL did not identify the private test cluster")

    print(f"PG_INITDB cluster={cluster} port={port}", flush=True)
    pg("initdb", "-D", str(data), "-U", USER, "-A", "trust", "-E", "UTF8", "--no-locale",
       timeout=55, capture_output=True)
    try:
        pg(
            "pg_ctl", "-D", str(data), "-l", str(cluster / "server.log"), "-w", "-t", "30",
            "-o", options, "start", timeout=40,
        )
        verify_identity("postgres")
        pg("createdb", *address, DATABASE)
        verify_identity(DATABASE)
        print(f"PG_TEST_IDENTITY database={DATABASE} host={HOST} port={port}", flush=True)
        url = f"postgresql+psycopg://{USER}@{HOST}:{port}/{DATABASE}"
        report = cluster / "pytest.xml"
        tested = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q",
             "--rootdir", ".", "-s", TEST, "--disable-warnings", "--tb=short", "--junitxml", str(report)],
            cwd=root, env=dict(env, ACCOUNTING_TEST_POSTGRES_URL=url, AIOS_DATABASE_URL=url),
            timeout=320, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace",
        )
        print(tested.stdout, end="", flush=True)
        if tested.returncode:
            raise RuntimeError(f"Quarter-close pytest exited with code {tested.returncode}")
        if not re.search(r"(?m)^2 passed(?:, \d+ warnings?)? in \d+(?:\.\d+)?s(?: \(\d+:\d{2}:\d{2}\))?$",
                         tested.stdout):
            raise RuntimeError("Quarter-close pytest did not report two ordinary passing tests")
        verify_pytest(report)
        if query(DATABASE, "select count(*) from pg_database where datname like 'acc_test_%'") != "0":
            raise RuntimeError("Temporary accounting fixture databases remained after pytest")
        print("PG_POSTFLIGHT remaining_fixture_databases=0", flush=True)
    finally:
        if pid.is_file():
            pg("pg_ctl", "-D", str(data), "-w", "-t", "30", "-m", "fast", "stop", timeout=40)
        if pid.exists():
            raise RuntimeError(f"PostgreSQL still running in {cluster}")
        print("PG_STOPPED", flush=True)
    if cluster.resolve(strict=True) != cluster or cluster.parent != temp_root:
        raise RuntimeError(f"Unexpected temporary cluster path {cluster}")
    shutil.rmtree(cluster)
    print("PG_TEMP_REMOVED", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness-root", type=Path)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    parser.add_argument("--erp-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        root = args.erp_root.resolve(strict=True)
        env = test_environment(root)
        scripts = args.harness_root / "scripts" if args.harness_root else Path(__file__).parent
        guard = (scripts / "erp_quarter_close.py").resolve(strict=True)
        checked = subprocess.run(
            [sys.executable, "-B", str(guard), "--erp-root", str(root)], cwd=root, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
            timeout=15,
        )
        print(checked.stdout, end="", flush=True)
        if checked.returncode == 1 and checked.stdout.startswith("PREFLIGHT REJECT "):
            return 1
        passed = re.fullmatch(
            r"PREFLIGHT PASS postings=\d+ cases=([a-z,-]+) fixture_sha256=([a-f0-9]{64}) elapsed_ms=\d+\.\d+\s*",
            checked.stdout,
        )
        fixture = root / FIXTURE
        if (checked.returncode or not passed or sorted(passed[1].split(",")) != sorted(CASES)
                or digest(fixture) != passed[2]):
            raise RuntimeError("Quarter fixture preflight could not be verified")
        # Keep a supplied Windows junction path for PostgreSQL's executable and share lookup.
        run_postgres(root, args.postgres_bin.absolute(), env)
        if digest(fixture) != passed[2]:
            raise RuntimeError("Quarter fixture changed during the test")
    except (OSError, ValueError, RuntimeError, ET.ParseError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr, end="", flush=True)
        print(f"QUARTER_CLOSE HOLD {error}", flush=True)
        return 2
    print("QUARTER_CLOSE PASS", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
