"""Offline checks for the developer-only response-decoding benchmark."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from scripts import benchmark_response_decoding as bench

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "benchmark_response_decoding.py"


def run_cli(root: Path, measure: str, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--source-tree",
            str(root),
            "--measure",
            measure,
            "--iterations",
            "2",
            "--batches",
            "2",
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
    )


def test_invalid_measurement_is_rejected(tmp_path: Path) -> None:
    output = tmp_path / "results.json"
    result = run_cli(ROOT, "network", output)
    assert result.returncode == 2
    assert "invalid choice" in result.stderr
    assert not output.exists()


def test_counts_are_per_physical_response(tmp_path: Path) -> None:
    output = tmp_path / "counts.json"
    result = run_cli(ROOT, "counts", output)
    assert result.returncode == 0, result.stderr
    assert output.is_file()
    report = json.loads(output.read_text())
    assert Path(report["source_tree"]) == ROOT
    workloads = report["workloads"]
    assert set(workloads) == {
        "tavily_small",
        "tavily_large",
        "deepseek_fetch",
        "keenable_inspector",
        "arxiv_small",
        "arxiv_large",
        "malformed_json",
        "retry_429",
    }
    for name, measurement in workloads.items():
        attempts = 2 if name == "retry_429" else 1
        counts = measurement["decodes_per_attempt"]
        assert len(counts) == len(measurement["fixture_bytes"]) == attempts
        assert min(counts) >= 1
        assert sum(counts) == measurement["decodes_per_request"]


async def test_preflight_rejects_wrong_native_result() -> None:
    case = replace(bench.workloads()[0], expected=[])
    with pytest.raises(AssertionError, match="unexpected native output"):
        await bench.preflight(case)


async def test_preflight_rejects_different_request_path() -> None:
    case = replace(bench.workloads()[0], path="/unexpected")
    with pytest.raises(AssertionError, match="request"):
        await bench.preflight(case)


def test_source_tree_cannot_fall_back_to_installed_gateway(tmp_path: Path) -> None:
    output = tmp_path / "results.json"
    result = run_cli(tmp_path, "counts", output)
    assert result.returncode == 2
    assert "--source-tree" in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    ("mode", "metric"), [("timing", "ns_per_operation"), ("memory", "peak_bytes")]
)
def test_separate_measurement_batches(tmp_path: Path, mode: str, metric: str) -> None:
    output = tmp_path / "results.json"
    result = run_cli(ROOT, mode, output)
    assert result.returncode == 0, result.stderr
    report = json.loads(output.read_text())
    assert report["measure"] == mode
    assert report["iterations"] == report["batches"] == 2
    for measurement in report["workloads"].values():
        assert len(measurement[metric]) == 2
        assert measurement["median"] == sum(measurement[metric]) / 2
        assert "Synthetic Markdown" not in output.read_text()
