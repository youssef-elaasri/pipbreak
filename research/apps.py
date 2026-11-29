"""Whole-app study: install popular open-source apps as their docs say, and run pipbreak on them.

Unlike upgrades.py there is no before/after: each app is installed once, from its default branch,
with the pins it ships, and pipbreak checks both the app's code and the installed packages against
each other (`--deps`). Anything it reports is a call that fails with the versions users get today.

    python research/apps.py fetch            # online: clone + install wheels
    python research/apps.py check            # offline: run pipbreak
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from mine import HERE, declared_dependencies, local_packages, requirement
from upgrades import install

SAMPLE = Path(os.environ.get("PIPBREAK_SAMPLE", HERE / "apps.json"))
WORK = Path(os.environ.get("PIPBREAK_WORK", HERE / "work"))
RESULTS = Path(os.environ.get("PIPBREAK_RESULTS", HERE / "results-apps"))


def slug(app: dict) -> str:
    return "app__" + app["repo"].replace("/", "__")


def read_requirements(path: Path, root: Path, seen: set | None = None) -> list[str]:
    """Requirement lines, following -r includes; copes with uv/pip-compile hashes and continuations."""
    seen = seen if seen is not None else set()
    if path in seen or not path.is_file():
        return []
    seen.add(path)
    deps = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip().rstrip("\\").strip()
        if line.startswith(("-r ", "--requirement ")):
            included = (path.parent / line.split(None, 1)[1]).resolve()
            if included.is_relative_to(root.resolve()):
                deps += read_requirements(included, root, seen)
        elif spec := requirement(line):
            deps.append(spec.split(" --hash", 1)[0].strip())
    return deps


def dependencies(app: dict, tree: Path) -> list[str]:
    if files := app.get("files"):
        deps = [d for f in files for d in read_requirements(tree / f, tree)]
    else:
        deps = declared_dependencies(tree / app.get("dir", "."))[0]
    return list(dict.fromkeys(deps))


def fetch(app: dict) -> dict:
    base = WORK / slug(app)
    status_file = base / "fetch.json"
    if status_file.exists():
        return json.loads(status_file.read_text(encoding="utf-8"))
    tree = base / "src"
    try:
        if not (tree / ".git").exists():
            tree.mkdir(parents=True, exist_ok=True)
            git = ["git", "-C", str(tree), "-c", "core.hooksPath=/dev/null"]
            subprocess.run(["git", "init", "-q", str(tree)], check=True)
            subprocess.run([*git, "fetch", "-q", "--depth=1", f"https://github.com/{app['repo']}.git", "HEAD"],
                           check=True, timeout=900, capture_output=True)
            subprocess.run([*git, "checkout", "-q", "FETCH_HEAD"], check=True, timeout=300, capture_output=True)
        head = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        deps = dependencies(app, tree)
        status = {"status": "ok" if deps else "no-dependencies", "head": head, "declared": len(deps),
                  "failed": install(deps, base / "deps") if deps else []}
    except Exception as exc:
        status = {"status": "fetch-error", "error": str(exc)[-800:]}
    status_file.write_text(json.dumps(status), encoding="utf-8")
    return status


def pipbreak(deps: Path, *args: str) -> list[dict]:
    cmd = [sys.executable, "-I", str(HERE / "run_check.py"), str(deps), "--format", "json", *args]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=5400, cwd=HERE)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"pipbreak failed: {result.stderr.strip()[-800:]}")


def with_source(findings: list[dict], base: Path) -> list[dict]:
    out = []
    for f in findings:
        path = Path(f["path"])
        try:
            line = path.read_text(encoding="utf-8", errors="replace").splitlines()[f["line"] - 1].strip()
            rel = path.resolve().relative_to(base.resolve()).as_posix()
        except (OSError, IndexError, ValueError):
            line, rel = "", f["path"]
        out.append(dict(f, path=rel, source=line))
    return out


def check(app: dict) -> dict:
    base = WORK / slug(app)
    record = dict(app)
    status_file = base / "fetch.json"
    if not status_file.exists():
        return dict(record, status="not-fetched")
    record.update(json.loads(status_file.read_text(encoding="utf-8")))
    if record["status"] != "ok":
        return record
    tree, deps = base / "src", base / "deps"
    try:
        local = [a for name in sorted(local_packages(tree)) for a in ("--local", name)]
        record["app"] = with_source(pipbreak(deps, *local, str(tree / app.get("code", "."))), base)
        record["dependencies"] = with_source(pipbreak(deps, "--deps"), base)
    except Exception as exc:
        return dict(record, status="check-error", error=str(exc)[-800:])
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["fetch", "check"])
    parser.add_argument("--only", help="owner/repo")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    apps = json.loads(SAMPLE.read_text(encoding="utf-8"))
    if args.only:
        apps = [a for a in apps if a["repo"] == args.only]
    RESULTS.mkdir(parents=True, exist_ok=True)
    for app in apps[:args.limit]:
        if args.stage == "fetch":
            s = fetch(app)
            print(f"{app['repo']}: {s['status']}, {s.get('declared', 0)} declared, "
                  f"{len(s.get('failed', []))} failed", flush=True)
        else:
            r = check(app)
            (RESULTS / f"{slug(app)}.json").write_text(json.dumps(r, indent=2), encoding="utf-8")
            errors = lambda fs: sum(f.get("severity") == "error" for f in fs)  # noqa: E731
            print(f"{app['repo']}: {r['status']}, app {len(r.get('app', []))} ({errors(r.get('app', []))} errors), "
                  f"deps {len(r.get('dependencies', []))} ({errors(r.get('dependencies', []))} errors)", flush=True)


if __name__ == "__main__":
    main()
