"""Build and verify implemented 030 stories with a loopback-only fixture."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys


def run(cmd, cwd, timeout=120):
    subprocess.run(cmd, cwd=cwd, timeout=timeout, check=True)


def isolated_frontend(root, output):
    workspace = output / "workspace"
    source = root / "frontend"
    frontend = workspace / root.name / "frontend"
    shutil.copytree(source, frontend, ignore=shutil.ignore_patterns("dist*", "node_modules", "*.tsbuildinfo"))
    shutil.copytree(source / "node_modules", frontend / "node_modules", ignore=shutil.ignore_patterns(".vite"))
    for item in (
        "specs/028-ace-bloomberg-terminal-ui/contracts/terminal-ui-contract.md",
        "specs/030-katyusha-ui-redesign/design/visual-design.md",
    ):
        if (root.parent / item).is_file():
            target = workspace / item
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root.parent / item, target)
    return frontend


def release_browsers(frontend, dist, baseline, output):
    paths = {}

    def check(label, script, *arguments, timeout=160):
        folder = output / label
        folder.mkdir()
        run(["node", f"tests/{script}", *map(str, arguments), str(folder),
             *(["--release"] if label == "navigation" else [])], frontend, timeout=timeout)
        paths[label] = str(folder)

    check("navigation", "katyusha030.us1.browser.mjs", "mvp", dist)
    check("routes", "katyusha030.routes.browser.mjs", dist)
    check("simulation-scroll", "katyusha030.simulation-scroll.browser.mjs", dist)
    check("rollback", "katyusha030.rollback.browser.mjs", dist, baseline)
    for story in ("us2", "us3", "us4", "us6"):
        check(story, f"katyusha030.{story}.browser.mjs", dist)

    run(["node", "tests/katyusha030.layout.browser.cjs", str(dist), str(output), "--release"],
        frontend, timeout=900)
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True)
    slices = parser.add_mutually_exclusive_group(required=True)
    slices.add_argument("--phase", choices=["baseline", "mvp", "release"])
    slices.add_argument("--story", choices=[f"US{i}" for i in range(1, 7)])
    parser.add_argument("--baseline-dist", type=Path, help="Archived pre-030 frontend bundle for a baseline replay.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    phase = args.phase or {"US1": "mvp", "US2": "us2", "US3": "us3", "US4": "us4", "US5": "us5", "US6": "us6"}.get(args.story)
    baseline_dist = args.baseline_dist.resolve() if args.baseline_dist else None
    if baseline_dist and (phase not in {"baseline", "release"} or not (baseline_dist / "index.html").is_file()):
        parser.error("--baseline-dist requires a baseline or release phase and an archived build with index.html.")
    if phase == "release" and not baseline_dist:
        parser.error("Release verification requires an archived pre-030 frontend via --baseline-dist.")
    root, output = Path(__file__).resolve().parents[1], args.output.resolve()
    if output.exists() or output.is_relative_to(root.parent):
        parser.error("Use a fresh output directory outside the project workspace.")
    output.mkdir(parents=True)
    frontend = isolated_frontend(root, output)
    dist = baseline_dist if phase == "baseline" and baseline_dist else output / "web-dist"
    tests = ["tests/bloombergTerminal028.test.mjs", "tests/campaignObserver029.test.mjs",
             "tests/campaignDraft029.test.mjs"]
    if phase != "baseline":
        tests.extend(["tests/katyusha030.foundation.test.mjs", "tests/katyusha030.navigation.test.mjs"])
    if phase in {"us4", "release"}:
        tests.extend(["tests/dossier022.test.mjs", "tests/qualityGuards025.test.mjs",
                      "tests/rescueTuner026.test.mjs", "tests/opsCenter027.test.mjs",
                      "tests/osmosis023.test.mjs", "tests/submissionHub024.test.mjs"])
        if phase == "us4":
            run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 "tests/test_alpha_library_021.py", "tests/test_dossier_watchlist_022.py"], root / "backend")
    if phase in {"us6", "release"}:
        args_backend = ["--release"] if phase == "release" else []
        run([sys.executable, "-B", "-m", "tests.auth030_offline", str(output), *args_backend], root / "backend")
    if phase == "release":
        run([sys.executable, "-B", "-m", "tests.contract030_offline", str(output)], root / "backend")
        run(["node", "tests/katyusha030.contract.mjs", str(output)], frontend)
    run(["node", "--test", *tests], frontend)
    if phase != "baseline" or not baseline_dist:
        run(["node", "node_modules/typescript/bin/tsc", "-b"], frontend)
        run(["node", "node_modules/vite/bin/vite.js", "build", "--outDir", str(dist)], frontend)
    stories = {}
    if phase == "release":
        stories = release_browsers(frontend, dist, baseline_dist, output)
    elif phase == "us5":
        run(["node", "tests/katyusha030.layout.browser.cjs", str(dist), str(output)], frontend, timeout=420)
    elif phase in {"us2", "us3", "us4", "us6"}:
        run(["node", f"tests/katyusha030.{phase}.browser.mjs", str(dist), str(output)], frontend, timeout=160)
    else:
        run(["node", "tests/katyusha030.us1.browser.mjs", phase, str(dist), str(output)], frontend)
    result = json.loads((output / "browser.json").read_text(encoding="utf-8"))
    report = {"phase": phase, "ok": True, "node_files": len(tests), "artifact": str(dist),
              "replayed_baseline": baseline_dist is not None, "reports": stories, **result}
    (output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
