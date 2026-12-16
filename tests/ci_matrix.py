"""Generate one core matrix per commit and check each independent receipt.

All labels and commands are fixed by this file. Only full commit IDs from git
are used as refs. A missing receipt or unexpected fallback is a failed check.
"""
from __future__ import annotations

import argparse
import ast
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HEX = re.compile("[0-9a-f]{40}")
# (lane, runner, Python, browser, dependencies)
CORE = (
    ("server22", "windows-2022", "3.10", "chrome", "base"),
    ("server25", "windows-2025", "3.14", "edge", "base"),
    ("arm64", "windows-11-arm", "3.13", "edge", "base"),
)
EXTRA = (
    ("minimum", "windows-2022", "3.10", "edge", "minimum"),
    ("optional", "windows-2025", "3.11", "chrome", "vision"),
    ("standard", "windows-2025", "3.12", "chrome", "base"),
    ("offline", "windows-2022", "3.13", "none", "base"),
)
PROBE = ("exploratory", "windows-2025", "3.15", "chrome", "base")
LANES = {row[0]: dict(lane=row[0], runner=row[1], python=row[2], browser=row[3], deps=row[4],
                      arch="arm64" if row[1] == "windows-11-arm" else "x64")
         for row in (*CORE, *EXTRA, PROBE)}


def sha(value: str) -> str:
    if not HEX.fullmatch(value or "") or value == "0" * 40:
        raise ValueError("Expected a nonzero 40-character git commit ID")
    return value


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def revisions(event: str, payload: dict, checkout: str) -> list[str]:
    checkout = sha(checkout)
    if event == "workflow_dispatch":
        return [checkout]
    if event == "push":
        end, base = sha(payload["after"]), payload["before"]
        if end != checkout:
            raise ValueError("Unexpected push revision")
        if base == "0" * 40:
            # New validation branch. Do not enqueue the entire upstream history.
            base = sha(git("merge-base", "refs/remotes/origin/main", end))
    elif event == "pull_request":
        pr = payload["pull_request"]
        base, end = pr["base"]["sha"], sha(pr["head"]["sha"])
    else:
        raise ValueError("Unsupported event")
    commits = git("rev-list", "--reverse", "--topo-order", f"{sha(base)}..{end}").splitlines()
    # Test the actual PR commits and the synthetic merge that would be integrated.
    return list(dict.fromkeys(sha(c) for c in [*commits, end, checkout]))


def matrix(commits: list[str], scope: str, lane: str) -> list[dict]:
    if scope not in ("core", "full", "install", "stability"):
        raise ValueError("Unknown scope")
    if lane != "all":
        lanes = [LANES[lane]]
    else:
        lanes = [LANES[row[0]] for row in ((*CORE, *EXTRA) if scope == "full" else CORE)]
    jobs = [dict(**options, sha=sha(commit), scope=scope)
            for commit in dict.fromkeys(commits) for options in lanes]
    if not 1 <= len(jobs) <= 256:
        raise ValueError("Invalid matrix size. Split this push to avoid dropping intermediate commits.")
    return jobs


@lru_cache(maxsize=64)
def inventory(commit: str | None = None) -> dict:
    """Independently enumerate the public regression methods for this exact source."""
    if __package__:
        from .run_evidence import inventory_hash
    else:
        from run_evidence import inventory_hash
    if commit is None:
        source = (ROOT / "tests/test_regression.py").read_bytes()
    else:
        source = subprocess.check_output(["git", "show", f"{sha(commit)}:tests/test_regression.py"], cwd=ROOT)
    tree = ast.parse(source)
    ids = [f"test_regression.{cls.name}.{method.name}"
           for cls in tree.body if isinstance(cls, ast.ClassDef)
           and any(ast.unparse(base) == "unittest.TestCase" for base in cls.bases)
           for method in cls.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
           and method.name.startswith("test_")]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Empty or duplicate regression test inventory")
    return dict(count=len(ids), fingerprint=inventory_hash(ids))


def version(value):
    if isinstance(value, str) and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", value):
        return tuple(map(int, value.split(".")))
    return (0,)


def validate(job: dict, report: dict) -> list[str]:
    errors = []
    def require(test, message):
        if not test:
            errors.append(message)
    expected = LANES[job["lane"]]
    require(report.get("sha") == sha(job["sha"]) and report.get("dirty") is False, "wrong or dirty revision")
    require(report.get("scope") == job["scope"] and report.get("lane") == job["lane"], "wrong scope or lane")
    wanted = job if "fingerprint" in job else inventory()
    require(report.get("tests") == wanted["count"] and report.get("inventory") == wanted["fingerprint"],
            "incomplete regression inventory")
    require(all(isinstance(report.get(k), list) for k in
                ("skips", "failures", "errors", "expected_failures", "unexpected_successes")), "missing test data")
    for scope, count in (("install", 2), ("stability", 10)):
        if job["scope"] in (scope, "full"):
            probe = report.get("probes", {}).get(scope, {})
            require(probe.get("sha") == job["sha"] and probe.get("scope") == scope and probe.get("ok") is True
                    and probe.get("rounds") == count and probe.get("run") == report.get("run")
                    and probe.get("attempt") == report.get("attempt") and bool(probe.get("run"))
                    and bool(probe.get("attempt"))
                    and probe.get("lane") == job["lane"],
                    "missing " + scope + " probe")
    require(report.get("os") == "Windows", "not Windows")
    require(report.get("process") == report.get("native") == expected["arch"], "CPU or Python emulation")
    require(report.get("driver") == ("ARM64" if expected["arch"] == "arm64" else "AMD64"), "driver")
    build = report.get("build") or 0
    os_id = {"windows-2022": (3, 20348), "windows-2025": (3, 26100),
             "windows-11-arm": (1, None)}[expected["runner"]]
    require(report.get("product_type") == os_id[0] and
            (build == os_id[1] if os_id[1] else build >= 22000), "OS build")
    require(report.get("python", "").startswith(expected["python"] + "."), "Python version")
    require(report.get("node") and all((report.get("shells", {}).get(shell) or "").startswith(prefix)
            for shell, prefix in (("powershell", "5.1."), ("pwsh", "7."))), "test tools unavailable")
    deps = report.get("deps", {})
    require((1, 22) <= version(deps.get("mcp")) < (2,) and version(deps.get("Pillow")) >= (10,),
            "core dependencies")
    allowed = {"audio": ("live", "degraded:no_endpoint", "degraded:service_not_running"),
               "ocr": ("live", "degraded:no_language"), "hud": ("live", "degraded:no_capture_exclusion"),
               "wgc": ("live", "degraded:hosted_no_frame", "degraded:unavailable"),
               "notifications": ("mock",), "extension": ("mock_node_vm",)}
    require(all(report.get("capabilities", {}).get(k) in values for k, values in allowed.items()),
            "unverified capability")
    if expected["deps"] == "minimum":
        require(deps.get("mcp") == "1.22.0" and deps.get("Pillow") == "10.0.0", "minimum versions")
    cv = deps.get("opencv-python") or deps.get("opencv-python-headless")
    vision = expected["deps"] == "vision"
    require(bool(cv) == bool(deps.get("numpy")) == vision, "optional dependencies")
    require(all(report.get("backends", {}).get(k) is vision for k in ("numpy", "opencv")),
            "optional backend failed to load or unexpectedly present")
    require(report.get("ok") is True and report.get("tests", 0) > 0
            and not any(report.get(key) for key in ("errors", "failures", "unexpected_successes",
                                                    "expected_failures")), "test outcome")
    browser = report.get("browser", {})
    skips = report.get("skips", [])
    require(browser.get("requested") == expected["browser"], "wrong browser requested")
    if expected["browser"] == "none":
        require(browser.get("contexts") == 0 and browser.get("actual") is None and
                browser.get("live_cdp") == "not_requested", "browser launched in disabled lane")
        require(skips and all(s.get("reason") == "Browser disabled for this lane" for s in skips),
                "missing or unexpected skips in disabled lane")
    else:
        require(not skips, "unexpected skips")
        vendor = r"(?:Chrome|HeadlessChrome)" if expected["browser"] == "chrome" else r"(?:Edg|Edge|Microsoft Edge)"
        require(re.fullmatch(vendor + r"/[0-9]+(?:[.][0-9]+)*", browser.get("product") or ""), "CDP product")
        # The established integration cases use over 50 separate contexts.
        require(browser.get("actual") == expected["browser"] and browser.get("contexts", 0) >= 50
                and browser.get("live_cdp") == "passed", "browser fallback or missing CDP")
    return errors


def index(jobs: list[dict], reports: list[dict]) -> list[dict]:
    rows = []
    for job in jobs:
        matches = [r for r in reports if r.get("lane") == job["lane"] and r.get("sha") == job["sha"]]
        errors = validate(job, matches[0]) if len(matches) == 1 else ["missing or duplicate receipt"]
        report = matches[0] if len(matches) == 1 else {}
        degraded = sorted(k for k, v in report.get("capabilities", {}).items()
                          if str(v).startswith("degraded:") and k in {"audio", "ocr", "wgc", "hud"})
        rows.append({"sha": job["sha"], "lane": job["lane"], "errors": errors,
                     "skips": len(report.get("skips", [])), "degraded": degraded})
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["plan", "check", "index"])
    parser.add_argument("--scope", default="core")
    parser.add_argument("--lane", default="all")
    parser.add_argument("--commit")
    parser.add_argument("--path", type=Path)
    args = parser.parse_args()
    if args.action == "plan":
        event = os.environ["GITHUB_EVENT_NAME"]
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text("utf-8"))
        commits = revisions(event, payload, os.environ["GITHUB_SHA"])
        if event != "workflow_dispatch":
            args.scope, args.lane = "core", "all"
        plan = {"include": [{**job, **inventory(job["sha"])}
                            for job in matrix(commits, args.scope, args.lane)]}
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("matrix=" + json.dumps(plan, separators=(",", ":")), file=out)
        print(json.dumps(plan, indent=2))
    elif args.action == "check":
        report = json.loads(args.path.read_text("utf-8"))
        report["lane"] = args.lane
        report["run"] = os.environ.get("GITHUB_RUN_ID")
        report["attempt"] = os.environ.get("GITHUB_RUN_ATTEMPT")
        report["scope"] = args.scope
        report["probes"] = {}
        for kind in ("install", "stability"):
            p = args.path.with_name(f"probe-{kind}.json")
            if p.is_file() and args.scope in (kind, "full"):
                report["probes"][kind] = json.loads(p.read_text("utf-8"))
        job, = matrix([sha(args.commit)], args.scope, args.lane)
        errors = validate(job, report)
        report["rejected"] = errors
        args.path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        if errors:
            raise SystemExit("Rejected: " + ", ".join(errors))
    else:
        jobs = json.loads(os.environ["EXPECTED_MATRIX"])["include"]
        rows = index(jobs, [json.loads(p.read_text("utf-8")) for p in args.path.rglob("receipt.json")])
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print("| Commit | Lane | Result | Skips | Degraded |\n|---|---|---|---|---|", file=summary)
            for row in rows:
                print(f"| {row['sha']} | {row['lane']} | {', '.join(row['errors']) or 'pass'} "
                      f"| {row['skips']} | {', '.join(row['degraded']) or '—'} |", file=summary)
        if any(row["errors"] for row in rows):
            raise SystemExit("Incomplete or rejected matrix receipts")


if __name__ == "__main__":
    main()
