"""Harbor adapter for MCP-RepairBench (arXiv 2611.39113, github.com/mcp-repair/mcp-repair-bench).

One Harbor task is generated per benchmark case (60 in release v1.0.0):

* ``environment/``  Python image (digest-pinned, taken from the upstream case Dockerfile) with
  the case's *buggy* source tree, downloaded from the public v1.0.0 GitHub release and
  checksum-verified at build time. No evaluator code or fixed source is visible to the agent.
* ``tests/``        upstream's shared runner and the case's ``repro.py`` / ``metadata.json``,
  unchanged. Harbor mounts them only at verification time.
* ``solution/``     the oracle installs the upstream *fixed* source tree (same release asset).

Grading is upstream's own: ``repro.py --variant fixed --repo-dir <repo>`` exits 0 only if the
repaired behavior and the preservation checks hold (no comparison with the developer patch).
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
from pathlib import Path

BENCHMARK_REPO_URL = "https://github.com/mcp-repair/mcp-repair-bench.git"
BENCHMARK_TAG = "v1.0.0"
RELEASE_DOWNLOAD = "https://github.com/mcp-repair/mcp-repair-bench/releases/download/" + BENCHMARK_TAG
DEFAULT_CONDITION = "issue-only"
CONDITIONS = {
    "issue-only": ("issue-only", "assembled_agent_visible_issue"),
    "specified": ("specified", "assembled_agent_visible_task"),
}

# Fallback environment for the one case whose upstream Dockerfile builds FROM another
# published (arm64-only) image instead of a base image.
DEFAULT_BASE = (
    "FROM python:3.12-slim@sha256:c3d81d25b3154142b0b42eb1e61300024426268edeb5b5a26dd7ddf64d9daf28\n\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl \\\n"
    "    && rm -rf /var/lib/apt/lists/*\n\n"
    "RUN python -m pip install --no-cache-dir pytest uv"
)

# Deterministic parity subset: every 4th case of the sorted case list (15 of 60, 25%).
PARITY_STRIDE = 4

TEMPLATE_DIR = Path(__file__).parent / "task-template"
CACHE_DIR = Path.home() / ".cache" / "harbor-adapters" / "mcp-repairbench"


def _sanitize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _render(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


def _base_and_run(dockerfile: str) -> str:
    """Keep FROM and RUN steps of the upstream case Dockerfile; drop COPY/WORKDIR/ENTRYPOINT.

    ``curl`` is added to the apt install line because the source tree is fetched at build time.
    """
    if re.search(r"^FROM\s+ghcr\.io/", dockerfile, flags=re.MULTILINE):
        return DEFAULT_BASE
    kept: list[str] = []
    in_run = False
    for line in dockerfile.splitlines():
        if in_run:
            kept.append(line)
            in_run = line.rstrip().endswith("\\")
            continue
        if line.startswith("FROM "):
            kept.append(line)
            kept.append("")
        elif line.startswith("RUN "):
            kept.append(line)
            in_run = line.rstrip().endswith("\\")
            if not in_run:
                kept.append("")
    text = "\n".join(kept).strip()
    text = text.replace("git ca-certificates", "git ca-certificates curl", 1)
    if "curl" not in text:
        raise ValueError("could not add curl to case Dockerfile base steps")
    return text


class MCPRepairBenchAdapter:
    def __init__(
        self,
        output_dir: Path,
        limit: int | None = None,
        overwrite: bool = False,
        task_ids: list[str] | None = None,
        benchmark_dir: Path | None = None,
        condition: str = DEFAULT_CONDITION,
        split: str = "full",
        **kwargs,
    ):
        if condition not in CONDITIONS:
            raise ValueError(f"condition must be one of {sorted(CONDITIONS)}")
        if split not in ("full", "parity"):
            raise ValueError("split must be 'full' or 'parity'")
        self.output_dir = Path(output_dir)
        self.limit = limit
        self.overwrite = overwrite
        self.task_ids = task_ids
        self.condition = condition
        self.split = split
        self.benchmark_dir = Path(benchmark_dir) if benchmark_dir else self._clone_benchmark()

    # ------------------------------------------------------------------ source
    @staticmethod
    def _clone_benchmark() -> Path:
        target = CACHE_DIR / f"mcp-repair-bench-{BENCHMARK_TAG}"
        if not (target / "benchmark" / "manifest.json").is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            subprocess.run(
                ["git", "clone", "--quiet", "--depth", "1", "--branch", BENCHMARK_TAG, BENCHMARK_REPO_URL, str(target)],
                check=True,
            )
        return target

    def _case_ids(self) -> list[str]:
        manifest = json.loads((self.benchmark_dir / "benchmark" / "manifest.json").read_text(encoding="utf-8"))
        ids = sorted(c["case_id"] for c in manifest["cases"])
        if self.split == "parity":
            ids = ids[::PARITY_STRIDE]
        if self.task_ids:
            wanted = set(self.task_ids)
            ids = [i for i in ids if i in wanted or _sanitize(i) in wanted]
        if self.limit is not None:
            ids = ids[: self.limit]
        return ids

    def _asset_index(self) -> dict[str, dict[str, str]]:
        path = self.benchmark_dir / "assets" / "source_release_assets.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            return {row["case_id"]: row for row in csv.DictReader(handle)}

    def _archive_index(self) -> dict[tuple[str, str], dict[str, str]]:
        path = self.benchmark_dir / "assets" / "source_archive_index.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            return {(row["case_id"], row["variant"]): row for row in csv.DictReader(handle)}

    # --------------------------------------------------------------- generation
    def run(self) -> None:
        assets = self._asset_index()
        archives = self._archive_index()
        case_ids = self._case_ids()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        for case_id in case_ids:
            self._generate_task(case_id, assets[case_id], archives)
        print(f"Generated {len(case_ids)} task(s) in {self.output_dir}")

    def _generate_task(self, case_id: str, asset: dict[str, str], archives: dict) -> None:
        task_id = _sanitize(case_id)
        task_dir = self.output_dir / task_id
        if task_dir.exists():
            if not self.overwrite:
                print(f"skip {task_id} (exists; use --overwrite)")
                return
            shutil.rmtree(task_dir)
        shutil.copytree(TEMPLATE_DIR, task_dir)

        bench = self.benchmark_dir
        metadata = json.loads((bench / "benchmark" / "cases" / f"{case_id}.json").read_text(encoding="utf-8"))
        folder, field = CONDITIONS[self.condition]
        task_input = json.loads((bench / "benchmark" / "inputs" / folder / f"{case_id}.json").read_text(encoding="utf-8"))
        buggy = archives[(case_id, "buggy")]
        fixed = archives[(case_id, "fixed")]
        group = metadata.get("labels", {}).get("fault_group", "")
        keywords = ["mcp", "bug-repair"] + ([_sanitize(group)] if group else [])

        values = {
            "TASK_ID": task_id,
            "CASE_ID": case_id,
            "REPOSITORY": task_input["repository"],
            "KEYWORDS": _toml_list(keywords),
            "PROBLEM_STATEMENT": task_input[field].strip(),
            "ASSET_URL": f"{RELEASE_DOWNLOAD}/{asset['asset_name']}",
            "ASSET_SHA256": asset["asset_sha256"],
            "BUGGY_SHA256": buggy["archive_sha256"],
            "FIXED_SHA256": fixed["archive_sha256"],
            "BUGGY_REVISION": buggy["revision"],
            "FIXED_REVISION": fixed["revision"],
        }

        case_dockerfile = (bench / "evaluator" / "cases" / case_id / "Dockerfile").read_text(encoding="utf-8")
        values["BASE_AND_RUN"] = _base_and_run(case_dockerfile)

        for relative in ("task.toml", "instruction.md", "environment/Dockerfile", "solution/solve.sh", "tests/test.sh"):
            path = task_dir / relative
            path.write_text(_render(path.read_text(encoding="utf-8"), values), encoding="utf-8")
        for script in (task_dir / "solution" / "solve.sh", task_dir / "tests" / "test.sh"):
            script.chmod(0o755)

        # Upstream evaluator, unchanged, mounted by Harbor only at verification time.
        shutil.copytree(bench / "evaluator" / "shared", task_dir / "tests" / "shared")
        shutil.copytree(bench / "evaluator" / "cases" / case_id, task_dir / "tests" / "case", ignore=shutil.ignore_patterns("Dockerfile"))
