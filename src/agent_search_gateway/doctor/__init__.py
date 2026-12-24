"""CLI preflight entry point until the instance configuration cutover."""

from collections.abc import Mapping

from ..config import load_toml, resolve_config
from ..providers.defaults import build_default_registry
from ..storage.paths import RuntimePaths
from .checks import _run_checks
from .filesystem import DirectoryProbe, probe_directory_writable
from .health import _probe_open_websearch_health
from .report import DoctorCheck, DoctorReport, DoctorStatus, render_doctor

__all__ = [
    "DoctorCheck",
    "DoctorReport",
    "DoctorStatus",
    "probe_directory_writable",
    "render_doctor",
    "run_doctor",
]


async def run_doctor(
    paths: RuntimePaths,
    *,
    environ: Mapping[str, str],
    directory_probe: DirectoryProbe = probe_directory_writable,
) -> DoctorReport:
    return await _run_checks(
        paths,
        directory_probe,
        _probe_open_websearch_health,
        load_toml,
        lambda data: resolve_config(data, build_default_registry(), environ).providers,
    )
