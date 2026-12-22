"""Run the implemented 029 acceptance slices on fresh synthetic state."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


def subprocess_env(root):
    paths = ("backend/tests", "backend", "backend/vendor")
    return {**os.environ, "PYTHONPATH": os.pathsep.join(str(root / path) for path in paths)}


def verify_frontend(root, out):
    """Regenerate into an isolated file and build a clean copy."""
    target = out / "frontend-check"
    frontend = target / "Katyusha-Order" / "frontend"
    shutil.copytree(root / "frontend", frontend, ignore=shutil.ignore_patterns("dist", "node_modules", "*.tsbuildinfo"))
    shutil.copytree(root / "frontend" / "node_modules", frontend / "node_modules",
                    ignore=shutil.ignore_patterns(".vite"))
    contract = Path("specs/028-ace-bloomberg-terminal-ui/contracts/terminal-ui-contract.md")
    if (root.parent / contract).is_file():
        (target / contract).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root.parent / contract, target / contract)
    generated = out / "api.generated.ts"
    codegen = """
import runpy, sys, pytest
from regular_campaigns.offline_env import OfflineNetwork
with pytest.MonkeyPatch.context() as patch:
    guard = OfflineNetwork()
    guard.install(patch)
    del sys.argv[0]
    runpy.run_path(sys.argv[0], run_name="__main__")
    assert not guard.attempts
"""
    env = subprocess_env(root)
    subprocess.run([sys.executable, "-c", codegen, str(root / "tools/generate_api_types.py"),
                    "--output", str(generated)], check=True, env=env, timeout=60)
    if generated.read_text(encoding="utf-8") != (root / "frontend/src/lib/api.generated.ts").read_text(encoding="utf-8"):
        raise RuntimeError("Generated API types differ from the tracked file.")
    subprocess.run(["node", "--test", "tests/campaignComparison029.test.mjs", "tests/campaignObserver029.test.mjs",
                    "tests/campaignDraft029.test.mjs", "tests/campaignSources029.test.mjs",
                    "tests/bloombergTerminal028.test.mjs", "tests/opsCenter027.test.mjs", "tests/campaignAllocation029.test.mjs"],
                   cwd=frontend, check=True, timeout=60)
    subprocess.run(["node", "node_modules/typescript/bin/tsc", "-b"], cwd=frontend, check=True, timeout=120)
    dist = out / "web-dist"
    subprocess.run(["node", "node_modules/vite/bin/vite.js", "build", "--outDir", str(dist)],
                   cwd=frontend, check=True, timeout=120)
    return dist


def verify_browsers(root, out, dist, modes):
    for mode in modes:
        target = out / ("web-" + mode)
        target.mkdir()
        args = [sys.executable, "-m", "regular_campaigns.web_fixture", str(root), str(dist), str(target)]
        if mode in {"comparison", "sources", "directions", "allocations", "audit", "release"}:
            args.append("--" + mode)
        subprocess.run(args, env=subprocess_env(root),
                       check=True, timeout=150)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True)
    parser.add_argument("--phase", choices=["foundation", "p1", "p2", "p3", "release"], default="foundation")
    parser.add_argument("--story", choices=[f"US{i}" for i in range(1, 10)])
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--web-dist", type=Path, help="Isolated frontend build for standalone US4 or US5 Edge acceptance.")
    args = parser.parse_args()
    p1 = not args.story and args.phase == "p1"
    p2 = not args.story and args.phase == "p2"
    p3 = not args.story and args.phase == "p3"
    release = not args.story and args.phase == "release"
    phase_build = p1 or p2 or p3 or release
    story = "US9" if p3 else "US7" if p2 else "US5" if p1 else args.story
    if args.web_dist and (phase_build or story not in {"US4", "US5"} or not (args.web_dist / "index.html").is_file()):
        parser.error("--web-dist must select a usable standalone US4 or US5 build.")
    web_dist = args.web_dist.resolve() if args.web_dist else None
    out = args.output.resolve()
    root = Path(__file__).resolve().parent.parent
    if out.exists() or out == root or out.is_relative_to(root):
        parser.error("Select a new output directory outside the checkout.")
    sys.path[:0] = [str(root / p) for p in ("backend/tests", "backend", "backend/vendor")]
    from regular_campaigns.offline_env import OfflineNetwork, configure
    import pytest

    # A new directory is also required for each independent state directory.
    out.mkdir(parents=True, exist_ok=False)
    configure(out / "runtime", root)
    os.environ["CAMPAIGN029_EVIDENCE"] = str(out)
    suite = root / "backend/tests"
    if story:
        files = [suite / "regular_campaigns" / f"test_us1_{suffix}.py" for suffix in ("contract", "pipeline")]
        expected = 4
        if story in {"US2", "US3", "US4", "US5", "US6", "US7", "US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us2_{suffix}.py" for suffix in ("handoffs", "probes"))
            expected += 14
            files.extend(suite / f"test_{name}.py" for name in (
                "alpha_library_021", "dossier_watchlist_022", "heuristics_022"))
        if story in {"US3", "US4", "US5", "US6", "US7", "US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us3_{suffix}.py"
                         for suffix in ("budget", "controls", "recovery"))
            files.extend(suite / "regular_campaigns" / f"test_{name}.py" for name in ("migration", "foundation"))
            files.extend(suite / f"test_ops_center_{name}027.py" for name in ("", "jobs_"))
            files.append(suite / "test_rescue_tuner_026.py")
            expected += 52
        if story in {"US4", "US5", "US6", "US7", "US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us4_{suffix}.py"
                         for suffix in ("observer", "correlation"))
            expected += 4
        if story in {"US5", "US6", "US7", "US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us5_{suffix}.py"
                         for suffix in ("isolation", "accounting"))
            expected += 9
        if story in {"US6", "US7", "US8", "US9"}:
            files.append(suite / "regular_campaigns" / "test_us6_sources.py")
            expected += 5
        if story in {"US7", "US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us7_{name}.py"
                         for name in ("memetic", "evolution", "combo"))
            expected += 7
        if story in {"US8", "US9"}:
            files.extend(suite / "regular_campaigns" / f"test_us8_{name}.py" for name in ("allocation", "radar"))
            expected += 10
        if story == "US9":
            files.extend(suite / "regular_campaigns" / f"test_us9_{name}.py" for name in ("history", "exports"))
            files.extend(suite / f"test_ops_center_{name}_027.py" for name in ("history", "knowledge", "overfit"))
            expected += 8
        if p1 or p2 or p3:
            files.extend(suite / f"test_{name}.py" for name in (
                "gateway_020", "osmosis_023", "submission_hub_024", "quality_guards_025"))
            expected += 4

    elif release:
        files = [suite / "regular_campaigns" / f"test_{name}.py" for name in (
            "foundation", "migration", "release", "us1_contract", "us1_pipeline", "us2_handoffs", "us2_probes",
            "us3_budget", "us3_controls", "us3_recovery", "us4_observer", "us4_correlation", "us5_accounting",
            "us9_history", "us9_exports",
        )]
        files.extend(suite / f"test_ops_center_{suffix}027.py" for suffix in ("", "jobs_"))
        expected = 85
    else:
        files = [suite / "regular_campaigns" / f"test_{name}.py" for name in ("migration", "foundation")]
        files += [suite / f"test_ops_center_{name}027.py" for name in ("", "jobs_")]
        expected = 5 + 32
    guard = OfflineNetwork()
    start = time.monotonic()
    with pytest.MonkeyPatch.context() as patch:
        guard.install(patch)
        code = pytest.main([
            "-c", str(root / "pyproject.toml"), "-q", "-p", "no:cacheprovider", "--basetemp", str(out / "pytest"),
            "--junitxml", str(out / "checks.xml"), "-o", "faulthandler_timeout=40",
            *map(str, files),
        ])
    suites = ET.parse(out / "checks.xml").getroot() if (out / "checks.xml").is_file() else None
    cases = list(suites.iter("testcase")) if suites is not None else []
    passed = sum(not list(case) for case in cases)
    network = {"external_attempts": len(guard.attempts), "brain_calls": 0, "submit_calls": 0, "external_ai_calls": 0}
    (out / "network.json").write_text(json.dumps(network, indent=2), encoding="utf-8")
    ok = not code and passed >= expected and not guard.attempts
    browser, frontend = None, None
    skipped = sum(case.find("skipped") is not None for case in cases)
    ok = ok and (not phase_build or skipped == 0)
    if ok and (web_dist or phase_build or story in {"US6", "US7", "US8", "US9"}):
        try:
            if phase_build or story in {"US6", "US7", "US8", "US9"}:
                web_dist = verify_frontend(root, out)
                frontend = True
            modes = ("release", "observer", "directions", "audit") if release else (
                "observer", "comparison", "sources", "directions", "allocations", "audit") if p3 else (
                "observer", "comparison", "sources", "directions") if p2 else ("observer", "comparison") if p1 else {
                "US5": ("comparison",), "US6": ("sources",), "US7": ("directions",), "US8": ("allocations",), "US9": ("audit",),
            }.get(story, ("observer",))
            browser = verify_browsers(root, out, web_dist, modes)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"Frontend or browser acceptance failed: {exc}", file=sys.stderr)
            browser = False
        ok = ok and browser
    detail = {"slice": args.story or args.phase, "fixture": "twn-fixture-1", "passed": passed,
              "tests": len(cases), "seconds": round(time.monotonic() - start, 2), "ok": ok,
              "browser": browser, "frontend": frontend, "skipped": skipped, **network}
    (out / "summary.json").write_text(json.dumps(detail, indent=2), encoding="utf-8")
    if (out / "campaign.json").is_file():
        campaign = json.loads((out / "campaign.json").read_text(encoding="utf-8"))
        (out / "ledger.json").write_text(json.dumps(campaign["result"]["budget"], indent=2), encoding="utf-8")
    print(json.dumps(detail))
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
