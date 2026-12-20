"""Launch and monitor BlenderTerrain background workers from Blender's UI."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import bpy

from ..catalog import (
    AcquisitionPlan,
    AcquisitionRequest,
    DatasetKind,
    LayerRequest,
    ProductSelection,
    SelectionBundle,
    SelectionMode,
    create_acquisition_plan,
    discover_candidates,
    load_bundled_catalog,
)
from ..core import (
    RESOURCE_PROFILES,
    RegionOfInterest,
    inspect_local_imagery,
    resolve_local_elevation_paths,
)
from ..errors import BlenderTerrainError, JobFormatError, UserInputError
from ..jobs.acquisition_job import AcquisitionJob
from ..jobs.models import DiscoveryJob, JobState
from ..jobs.storage import (
    read_acquisition_job,
    read_discovery_job,
    read_progress_events,
    request_cancellation,
    write_acquisition_job,
    write_discovery_job,
)
from ..providers.registry import (
    imagery_temporal_policy,
    source_discovery_summary,
    supports_catalog_availability,
    supports_imagery_discovery,
    worker_session_data,
)
from .properties import has_roi_input, requested_elevation_resolution, requested_imagery_options

_POLL_INTERVAL_SECONDS = 0.25
_TERMINAL_STATES = {
    JobState.COMPLETE.value,
    JobState.COMPLETE_WITH_WARNINGS.value,
    JobState.CANCELLED.value,
    JobState.NO_COVERAGE.value,
    JobState.PROVIDER_CHANGED.value,
    JobState.NETWORK_ERROR.value,
    JobState.INVALID_DATA.value,
}
_extension_package = ""


@dataclass(slots=True)
class _ActiveJob:
    process: subprocess.Popen[bytes]
    directory: Path
    scene_name: str
    mode: str
    last_sequence: int = -1
    result_applied: bool = False
    event_offset: int = 0
    started_monotonic: float = 0.0
    request_key: str = ""
    stale: bool = False


_active_job: _ActiveJob | None = None


def _request_key(properties: Any) -> str:
    """Bind worker results to geometry and settings, rather than only its bbox."""
    names = (
        "roi_geometry_json", "roi_input_mode", "west", "south", "east", "north",
        "elevation_source", "product", "imagery_product", "elevation_resolution", "imagery_gsd",
        "imagery_start_date", "imagery_end_date", "imagery_max_cloud", "bathymetry_mode",
        "tiling_mode", "manual_tile_rows", "manual_tile_columns", "resource_profile",
        "local_elevation_path", "local_imagery_path",
    )
    return json.dumps([getattr(properties, name) for name in names], separators=(",", ":"))


def configure(extension_package: str) -> None:
    """Record the installed extension identifier used to find preferences."""

    global _extension_package
    _extension_package = extension_package


def recover_interrupted_jobs() -> int:
    """Unlock scenes that persisted a worker no longer owned by this process."""

    if _active_job is not None or not hasattr(bpy.data, "scenes"):
        return 0
    recovered = 0
    for scene in bpy.data.scenes:
        properties = scene.blender_terrain_roi
        if not properties.job_active:
            continue
        mode = properties.active_job_mode
        properties.job_active = False
        properties.active_job_mode = ""
        properties.job_state = JobState.INVALID_DATA.value
        properties.job_progress = 1.0
        properties.job_message = "Previous background task was interrupted; retry when ready"
        if mode in {"provider_discovery", "local_discovery", "imagery_discovery"}:
            properties.discovery_ready = False
            properties.discovery_summary = ""
        elif mode == "provider_availability":
            properties.product_availability_json = "[]"
            properties.product_availability_summary = ""
        else:
            properties.delivery_ready = False
            properties.delivery_summary = ""
            properties.delivery_result_path = ""
            properties.imagery_available = False
            properties.imagery_size_mib = 0.0
        recovered += 1
    return recovered


def schedule_interrupted_job_recovery() -> None:
    """Recover now or defer until Blender releases registration-time data access."""

    if hasattr(bpy.data, "scenes"):
        recover_interrupted_jobs()
    elif not bpy.app.timers.is_registered(_recover_interrupted_jobs_on_timer):
        bpy.app.timers.register(_recover_interrupted_jobs_on_timer, first_interval=0.0)


def _recover_interrupted_jobs_on_timer() -> None:
    recover_interrupted_jobs()


_automatic_check_due = 0.0
_automatic_check_scene = ""


def schedule_source_check(context: bpy.types.Context) -> None:
    """Debounce edits and run validation on Blender's main thread."""

    global _automatic_check_due, _automatic_check_scene
    if context.scene is None or not has_roi_input(context.scene.blender_terrain_roi):
        return
    _automatic_check_scene = context.scene.name
    _automatic_check_due = time.monotonic() + 0.8
    if not bpy.app.timers.is_registered(_automatic_source_check):
        bpy.app.timers.register(_automatic_source_check, first_interval=0.8)


def _automatic_source_check() -> float | None:
    remaining = _automatic_check_due - time.monotonic()
    if remaining > 0:
        return remaining
    if bpy.context.scene is None or bpy.context.scene.name != _automatic_check_scene:
        return None
    properties = bpy.context.scene.blender_terrain_roi
    if not has_roi_input(properties):
        return None
    if properties.job_active:
        return 0.5
    try:
        needs_validation = not properties.is_valid or (
            not properties.output_plan_ready and not properties.output_budget_message
        )
        if needs_validation and bpy.ops.blender_terrain.validate_roi() != {"FINISHED"}:
            return None
        if not properties.discovery_ready and (
            bpy.app.online_access or properties.elevation_source == "LOCAL"
        ):
            start_discovery(bpy.context)
    except (BlenderTerrainError, RuntimeError, OSError, ValueError) as exc:
        properties.validation_message = str(exc).removeprefix("Error: ")
        properties.job_message = properties.validation_message
    return None


def start_discovery(context: bpy.types.Context) -> None:
    """Persist the current request and launch a factory-startup Blender worker."""

    properties = context.scene.blender_terrain_roi
    if not properties.is_valid:
        raise UserInputError("Validate the ROI before discovering sources")
    properties.discovery_ready = False
    if properties.elevation_source == "LOCAL":
        _start_worker(
            context,
            properties,
            "local_discovery",
            "Starting local raster validation",
        )
        return
    if properties.imagery_product != "NONE" and supports_imagery_discovery(
        properties.imagery_product
    ):
        _start_imagery_discovery_worker(context, properties)
        return
    product = load_bundled_catalog().product(properties.product)
    if not supports_catalog_availability(product.provider_id):
        region = RegionOfInterest.from_geojson_geometry(json.loads(properties.roi_geometry_json))
        count, summary = source_discovery_summary(product, region.bounds)
        properties.discovered_file_count = count
        properties.discovery_summary = summary
        if properties.bathymetry_mode != "NONE":
            bathymetry = load_bundled_catalog().product(properties.bathymetry_mode)
            properties.discovery_summary += f"; {bathymetry.name} source windows required"
        if properties.imagery_product != "NONE":
            properties.discovery_summary += f"; {properties.imagery_product} imagery required"
        properties.discovery_ready = True
        properties.job_state = JobState.COMPLETE.value
        properties.job_progress = 1.0
        properties.job_message = (
            "Source windows estimated; valid pixels are checked during download"
        )
        return
    _start_worker(
        context,
        properties,
        "provider_discovery",
        "Starting provider source discovery",
    )


def start_delivery(context: bpy.types.Context) -> None:
    """Launch confirmed data acquisition in a background worker."""

    properties = context.scene.blender_terrain_roi
    if not properties.is_valid or not properties.discovery_ready:
        raise UserInputError("Discover the current sources before downloading data")
    if not properties.output_plan_ready:
        raise UserInputError(
            properties.output_budget_message or "Validate the output settings first"
        )
    if (
        properties.elevation_source == "ONLINE"
        and properties.imagery_kind != "NONE" and properties.imagery_product == "NONE"
    ):
        raise UserInputError("Choose an imagery source or select No Imagery")
    properties.delivery_summary = ""
    if properties.elevation_source != "LOCAL":
        _start_acquisition_worker(context, properties)
        return
    _start_worker(context, properties, "local_delivery", "Starting local raster processing")


def _start_acquisition_worker(context: bpy.types.Context, properties: Any) -> None:
    """Persist the confirmed global product choice and launch its portable worker."""

    global _active_job
    if _active_job is not None:
        raise UserInputError("Another BlenderTerrain job is already running")
    if not bpy.app.online_access:
        raise UserInputError("Blender online access is disabled in Preferences")
    cache_directory = configured_cache_directory(context)
    task_id = str(uuid4())
    if not properties.import_id:
        properties.import_id = str(uuid4())
    job_directory = cache_directory / "jobs" / task_id
    write_acquisition_job(
        job_directory / "job.json",
        _acquisition_job_from_properties(properties, task_id),
    )
    _launch_worker(
        context,
        properties,
        "acquisition",
        f"Starting {properties.product} acquisition",
        job_directory,
    )


def _start_imagery_discovery_worker(context: bpy.types.Context, properties: Any) -> None:
    """Launch dynamic imagery discovery without blocking Blender's UI."""

    global _active_job
    if _active_job is not None:
        raise UserInputError("Another BlenderTerrain job is already running")
    if not bpy.app.online_access:
        raise UserInputError("Blender online access is disabled in Preferences")
    cache_directory = configured_cache_directory(context)
    task_id = str(uuid4())
    if not properties.import_id:
        properties.import_id = str(uuid4())
    job_directory = cache_directory / "jobs" / task_id
    write_acquisition_job(
        job_directory / "job.json",
        _acquisition_job_from_properties(properties, task_id),
    )
    _launch_worker(
        context,
        properties,
        "imagery_discovery",
        "Searching imagery scenes",
        job_directory,
    )


def _acquisition_job_from_properties(properties: Any, task_id: str) -> AcquisitionJob:
    region = RegionOfInterest.from_geojson_geometry(json.loads(properties.roi_geometry_json))
    plan = _acquisition_plan_from_properties(properties, region)
    elevation_limit, imagery_limit = RESOURCE_PROFILES[properties.resource_profile]
    return AcquisitionJob(
        task_id,
        properties.import_id,
        plan,
        elevation_limit,
        region,
        properties.manual_tile_rows if properties.tiling_mode == "MANUAL" else None,
        properties.manual_tile_columns if properties.tiling_mode == "MANUAL" else None,
        imagery_limit,
    )


def _acquisition_plan_from_properties(properties: Any, region: RegionOfInterest) -> AcquisitionPlan:
    """Build the confirmed global plan represented by the current UI controls."""

    catalog = load_bundled_catalog()
    product = catalog.product(properties.product)
    layer = LayerRequest(
        product.capabilities.kind,
        requested_elevation_resolution(properties),
    )
    layers = [layer]
    selections = [
        ProductSelection(
            product.provider_id,
            product.id,
            product.capabilities.kind,
            SelectionMode.MANUAL,
            True,
        )
    ]
    candidate_sets = [discover_candidates(catalog, region, product.capabilities.kind)]
    if properties.bathymetry_mode != "NONE":
        bathymetry_product = catalog.product(properties.bathymetry_mode)
        bathymetry_layer = LayerRequest(
            DatasetKind.BATHYMETRY,
            bathymetry_product.capabilities.native_resolution_m,
        )
        layers.append(bathymetry_layer)
        selections.append(
            ProductSelection(
                bathymetry_product.provider_id,
                bathymetry_product.id,
                DatasetKind.BATHYMETRY,
                SelectionMode.MANUAL,
                True,
            )
        )
        candidate_sets.append(discover_candidates(catalog, region, DatasetKind.BATHYMETRY))
    if properties.imagery_product != "NONE":
        imagery_product = catalog.product(properties.imagery_product)
        temporal_policy = imagery_temporal_policy(
            imagery_product,
            properties.imagery_start_date,
            properties.imagery_end_date,
            properties.imagery_max_cloud,
        )
        imagery_layer = LayerRequest(
            DatasetKind.IMAGERY,
            properties.selected_imagery_gsd
            or imagery_product.capabilities.native_resolution_m,
            temporal_policy,
        )
        layers.append(imagery_layer)
        selections.append(
            ProductSelection(
                imagery_product.provider_id,
                imagery_product.id,
                DatasetKind.IMAGERY,
                SelectionMode.MANUAL,
                True,
                temporal_policy,
            )
        )
        candidate_sets.append(discover_candidates(catalog, region, DatasetKind.IMAGERY))
    request = AcquisitionRequest(region.bounds, tuple(layers), region=region)
    return create_acquisition_plan(
        request,
        SelectionBundle(tuple(selections)),
        tuple(candidate_sets),
    )


def start_availability(context: bpy.types.Context) -> None:
    """Check all official elevation products for the current ROI in the background."""

    properties = context.scene.blender_terrain_roi
    if not properties.roi_geometry_json:
        raise UserInputError("Validate or select the ROI before checking product availability")
    properties.product_availability_json = "[]"
    properties.product_availability_summary = ""
    _start_worker(
        context,
        properties,
        "provider_availability",
        "Starting product availability check",
    )


def _start_worker(context: bpy.types.Context, properties: Any, mode: str, message: str) -> None:
    global _active_job
    if _active_job is not None:
        raise UserInputError("Another BlenderTerrain job is already running")
    cache_directory = configured_cache_directory(context)
    task_id = str(uuid4())
    if not properties.import_id:
        properties.import_id = str(uuid4())
    job_directory = cache_directory / "jobs" / task_id
    job_path = job_directory / "job.json"
    job = _job_from_properties(task_id, properties.import_id, properties)
    if _job_requires_network(job, mode) and not bpy.app.online_access:
        raise UserInputError("Blender online access is disabled in Preferences")
    write_discovery_job(job_path, job)
    _launch_worker(context, properties, mode, message, job_directory)


def retry_last_job(context: bpy.types.Context) -> None:
    """Relaunch the last persisted request with a new task identity."""

    properties = context.scene.blender_terrain_roi
    if _active_job is not None:
        raise UserInputError("Another BlenderTerrain job is already running")
    previous_path = Path(properties.last_job_path)
    cache_directory = configured_cache_directory(context)
    jobs_directory = (cache_directory / "jobs").resolve()
    try:
        resolved_previous = previous_path.expanduser().resolve(strict=True)
        resolved_previous.relative_to(jobs_directory)
    except (OSError, ValueError) as exc:
        raise UserInputError("The previous job is no longer available in the cache") from exc
    mode = properties.last_job_mode
    if mode not in {
        "provider_discovery",
        "provider_availability",
        "acquisition",
        "imagery_discovery",
        "local_discovery",
        "local_delivery",
    }:
        raise UserInputError("The previous job mode cannot be retried")
    if mode in {"acquisition", "imagery_discovery"}:
        previous_acquisition = read_acquisition_job(resolved_previous)
        if not bpy.app.online_access:
            raise UserInputError("Blender online access is disabled in Preferences")
        task_id = str(uuid4())
        job_directory = cache_directory / "jobs" / task_id
        write_acquisition_job(
            job_directory / "job.json",
            replace(previous_acquisition, task_id=task_id),
        )
        properties.import_id = previous_acquisition.import_id
        _launch_worker(
            context,
            properties,
            mode,
            "Retrying previous acquisition job",
            job_directory,
        )
        return
    previous = read_discovery_job(resolved_previous)
    if _job_requires_network(previous, mode) and not bpy.app.online_access:
        raise UserInputError("Blender online access is disabled in Preferences")
    task_id = str(uuid4())
    job_directory = cache_directory / "jobs" / task_id
    write_discovery_job(job_directory / "job.json", replace(previous, task_id=task_id))
    properties.import_id = previous.import_id
    _launch_worker(
        context,
        properties,
        mode,
        f"Retrying previous {mode} job",
        job_directory,
    )


def _job_requires_network(job: DiscoveryJob, mode: str) -> bool:
    return (
        mode == "provider_availability"
        or mode == "provider_discovery"
        or not job.local_elevation_paths
        or (job.use_imagery and job.local_imagery_path is None)
    )


def _launch_worker(
    context: bpy.types.Context,
    properties: Any,
    mode: str,
    message: str,
    job_directory: Path,
) -> None:
    global _active_job
    job_path = job_directory / "job.json"

    worker_entry = Path(__file__).resolve().parents[1] / "jobs" / "worker_entry.py"
    command = [
        bpy.app.binary_path,
        "--background",
        "--factory-startup",
        "--python-exit-code",
        "1",
        "--python",
        str(worker_entry),
        "--",
        str(job_path),
    ]
    command.append(mode)
    sessions = {}
    if mode == "acquisition":
        job = read_acquisition_job(job_path)
        sessions = worker_session_data(
            [selection.provider_id for selection in job.plan.selections.selections]
        )
    session_input = json.dumps(sessions, ensure_ascii=False).encode("utf-8") if sessions else b""
    if len(session_input) > 4096:
        raise UserInputError("Provider account input is too large")
    if session_input:
        command.append("--sessions-stdin")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log_path = job_directory / "worker.log"
    try:
        with log_path.open("wb") as log_stream:
            process = subprocess.Popen(
                command,
                cwd=worker_entry.parents[2],
                stdin=subprocess.PIPE if session_input else subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
            )
            if session_input:
                try:
                    assert process.stdin is not None
                    process.stdin.write(session_input)
                    process.stdin.close()
                except (OSError, AssertionError):
                    process.terminate()
                    process.wait(timeout=10)
                    raise UserInputError(
                        "Cannot send the private provider session to the worker"
                    ) from None
    except OSError as exc:
        raise UserInputError(f"Cannot start the Blender background worker: {exc}") from exc

    _active_job = _ActiveJob(
        process,
        job_directory,
        context.scene.name,
        mode,
        started_monotonic=time.monotonic(),
        request_key=_request_key(properties),
    )
    properties.job_active = True
    properties.active_job_mode = mode
    properties.job_state = JobState.VALIDATING.value
    properties.job_progress = 0.0
    properties.job_message = message
    properties.job_event_history = json.dumps([{"message": message, "progress": 0.0}])
    properties.delivery_metrics_summary = ""
    properties.last_job_path = str(job_path)
    properties.last_job_mode = mode
    if mode in {
        "provider_discovery", "local_discovery", "imagery_discovery",
        "acquisition", "local_delivery",
    }:
        properties.discovery_summary = ""
    if not bpy.app.timers.is_registered(_poll_active_job):
        bpy.app.timers.register(_poll_active_job, first_interval=_POLL_INTERVAL_SECONDS)


def cancel_discovery() -> None:
    """Ask the current worker to stop at its next safe checkpoint."""

    if _active_job is None:
        raise UserInputError("There is no active job to cancel")
    request_cancellation(_active_job.directory)
    properties = _scene_properties(_active_job.scene_name)
    if properties is not None:
        properties.job_message = "Cancellation requested; waiting for the current request"


def shutdown() -> None:
    """Stop monitoring and terminate only the worker owned by this extension."""

    global _active_job
    if bpy.app.timers.is_registered(_automatic_source_check):
        bpy.app.timers.unregister(_automatic_source_check)
    if bpy.app.timers.is_registered(_recover_interrupted_jobs_on_timer):
        bpy.app.timers.unregister(_recover_interrupted_jobs_on_timer)
    if bpy.app.timers.is_registered(_poll_active_job):
        bpy.app.timers.unregister(_poll_active_job)
    if _active_job is not None:
        properties = _scene_properties(_active_job.scene_name)
        if _active_job.process.poll() is None:
            request_cancellation(_active_job.directory)
            _active_job.process.terminate()
        if properties is not None:
            properties.job_active = False
            properties.active_job_mode = ""
            properties.job_state = JobState.CANCELLED.value
            properties.job_progress = 1.0
            properties.job_message = "Background task stopped because the extension closed"
    _active_job = None


def has_active_job() -> bool:
    """Return whether this Blender process owns a running discovery job."""

    return _active_job is not None


def timer_is_registered() -> bool:
    """Expose timer ownership for Blender registration smoke tests."""

    return bpy.app.timers.is_registered(_poll_active_job)


def _poll_active_job() -> float | None:
    global _active_job
    active = _active_job
    if active is None:
        return None
    properties = _scene_properties(active.scene_name)
    if properties is None:
        _stop_orphaned_job(active)
        _active_job = None
        return None

    if active.request_key and active.request_key != _request_key(properties):
        if not active.stale:
            request_cancellation(active.directory)
            active.stale = True
        if active.process.poll() is None:
            return _POLL_INTERVAL_SECONDS
        properties.job_active = False
        properties.active_job_mode = ""
        properties.job_state = ""
        properties.job_message = "Previous result ignored because the area or source changed"
        properties.job_event_history = "[]"
        properties.last_job_path = ""
        _active_job = None
        if bpy.context.scene.name == active.scene_name:
            schedule_source_check(bpy.context)
        _redraw_extension_ui()
        return None

    changed = _apply_new_events(active, properties)
    result_error = ""
    result_path = active.directory / "result.json"
    if result_path.is_file() and not active.result_applied:
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
            if not isinstance(result, dict):
                raise ValueError("Result must be a JSON object")
            if result.get("state") not in _TERMINAL_STATES:
                raise ValueError("Result has no valid terminal state")
            _apply_result(active, properties, result)
        except (BlenderTerrainError, OSError, ValueError, TypeError, KeyError) as exc:
            result_error = f"Cannot read background result: {exc}"
        else:
            active.result_applied = True
            changed = True

    if changed:
        _redraw_extension_ui()

    return_code = active.process.poll()
    if active.result_applied and return_code is not None:
        _active_job = None
        return None
    if return_code is not None:
        properties.job_active = False
        properties.active_job_mode = ""
        properties.job_state = JobState.INVALID_DATA.value
        properties.job_progress = 1.0
        properties.job_message = (
            f"{result_error} (worker exit {return_code})" if result_error
            else f"Background worker stopped without a result (exit {return_code})"
        )
        _redraw_extension_ui()
        _active_job = None
        return None
    return _POLL_INTERVAL_SECONDS


def _apply_new_events(active: _ActiveJob, properties: Any) -> bool:
    events_path = active.directory / "events.jsonl"
    try:
        events, active.event_offset = read_progress_events(events_path, active.event_offset)
    except JobFormatError:
        return False
    changed = False
    history = _event_history(properties.job_event_history)
    for event in events:
        if event.sequence <= active.last_sequence:
            continue
        active.last_sequence = event.sequence
        displayed_progress = max(properties.job_progress, event.progress)
        properties.job_state = event.state.value
        properties.job_progress = displayed_progress
        properties.job_message = event.message
        history.append({"message": event.message, "progress": displayed_progress})
        changed = True
    if changed:
        properties.job_event_history = json.dumps(history[-6:])
    return changed


def _event_history(serialized: str) -> list[dict[str, object]]:
    try:
        values = json.loads(serialized)
    except json.JSONDecodeError:
        return []
    if not isinstance(values, list):
        return []
    history: list[dict[str, object]] = []
    for value in values:
        if isinstance(value, str):
            history.append({"message": value, "progress": None})
        elif (
            isinstance(value, dict)
            and isinstance(value.get("message"), str)
            and (value.get("progress") is None or isinstance(value.get("progress"), (int, float)))
        ):
            history.append({"message": value["message"], "progress": value.get("progress")})
    return history


def _redraw_extension_ui() -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES", "STATUSBAR"}:
                area.tag_redraw()


def _apply_result(active: _ActiveJob, properties: Any, result: dict[str, Any]) -> None:
    state = str(result.get("state", JobState.INVALID_DATA.value))
    if state not in _TERMINAL_STATES:
        state = JobState.INVALID_DATA.value
    properties.job_active = False
    properties.active_job_mode = ""
    properties.job_state = state
    properties.job_progress = 1.0
    if state in {JobState.COMPLETE.value, JobState.COMPLETE_WITH_WARNINGS.value}:
        if active.mode == "provider_availability":
            availability = result.get("availability", [])
            if not isinstance(availability, list):
                availability = []
            properties.product_availability_json = json.dumps(availability)
            available_count = sum(
                entry.get("status") == "AVAILABLE"
                for entry in availability
                if isinstance(entry, dict)
            )
            properties.product_availability_summary = (
                f"{available_count} of {len(availability)} products available for this ROI"
            )
            warnings = result.get("warnings", [])
            properties.job_message = (
                str(warnings[0]) if warnings else "Product availability check completed"
            )
            return
        if active.mode == "imagery_discovery":
            discovery = result.get("imagery_discovery", {})
            if not isinstance(discovery, dict):
                discovery = {}
            count = int(discovery.get("scene_count", 0) or 0)
            earliest = str(discovery.get("earliest_acquisition", ""))[:10]
            latest = str(discovery.get("latest_acquisition", ""))[:10]
            minimum_cloud = float(discovery.get("minimum_cloud_percent", 0.0) or 0.0)
            maximum_cloud = float(discovery.get("maximum_cloud_percent", 0.0) or 0.0)
            imagery_name = load_bundled_catalog().product(
                str(discovery.get("product_id", properties.imagery_product))
            ).name
            properties.discovered_file_count = count
            properties.discovery_summary = (
                f"{properties.product} elevation; {imagery_name}: {count} scene(s), "
                f"{earliest} to {latest}, cloud {minimum_cloud:g}-{maximum_cloud:g}%"
            )
            if properties.bathymetry_mode != "NONE":
                bathymetry_name = load_bundled_catalog().product(
                    properties.bathymetry_mode
                ).name
                properties.discovery_summary += f"; {bathymetry_name} bathymetry"
            properties.discovery_ready = True
            properties.job_message = f"{imagery_name} coverage confirmed for the ROI"
            return
        if active.mode in {"acquisition", "local_delivery"}:
            elevation_count = len(result.get("elevation_paths", []))
            imagery_count = len(result.get("imagery_paths", []))
            bathymetry_count = len(result.get("bathymetry", []))
            terrain_count = len(result.get("processed_elevation", []))
            imagery_paths = tuple(Path(path) for path in result.get("imagery_paths", []))
            properties.imagery_size_mib = sum(
                path.stat().st_size for path in imagery_paths if path.is_file()
            ) / (1024 * 1024)
            properties.imagery_available = imagery_count > 0
            properties.delivery_ready = True
            properties.delivery_result_path = str(active.directory / "result.json")
            properties.delivery_summary = (
                f"Prepared {elevation_count} elevation, {bathymetry_count} bathymetry, "
                f"{imagery_count} imagery and {terrain_count} terrain tile(s)"
            )
            timings = result.get("timings_seconds", {})
            reuse = result.get("cache_reuse", {})
            if not isinstance(timings, dict):
                timings = {}
            if not isinstance(reuse, dict):
                reuse = {}
            total_seconds = float(timings.get("total", 0.0) or 0.0)
            reused = int(reuse.get("elevation_files", 0) or 0) + int(
                reuse.get("imagery_files", 0) or 0
            )
            properties.delivery_metrics_summary = (
                f"Completed in {total_seconds:.1f} s; reused {reused} cached file(s)"
            )
            warnings = result.get("warnings", [])
            properties.job_message = (
                str(warnings[0])
                if state == JobState.COMPLETE_WITH_WARNINGS.value and warnings
                else "Data download completed"
            )
            return
        count = len(result.get("items", []))
        estimated_mb = result.get("estimated_download_mb")
        properties.discovered_file_count = count
        properties.estimated_download_mb = float(estimated_mb or 0.0)
        size_text = (
            f", approximately {properties.estimated_download_mb:.1f} MB"
            if estimated_mb is not None
            else ", size unavailable"
        )
        parts = [f"{count} elevation source file(s){size_text}"]
        if properties.bathymetry_mode != "NONE":
            parts.append(
                f"{load_bundled_catalog().product(properties.bathymetry_mode).name} "
                "bathymetry"
            )
        if properties.imagery_product != "NONE":
            parts.append(f"{properties.imagery_product} imagery")
        properties.discovery_summary = "; ".join(parts)
        properties.discovery_ready = True
        properties.job_message = "Source discovery completed"
    else:
        if active.mode in {"provider_discovery", "local_discovery", "imagery_discovery"}:
            properties.discovery_summary = ""
            properties.discovery_ready = False
        elif active.mode == "provider_availability":
            properties.product_availability_json = "[]"
            properties.product_availability_summary = ""
        else:
            properties.delivery_ready = False
            properties.delivery_summary = ""
            properties.imagery_available = False
            properties.imagery_size_mib = 0.0
        properties.job_message = str(result.get("error", f"Discovery ended as {state}"))


def configured_cache_directory(context: bpy.types.Context) -> Path:
    """Return the configured cache root after creating and validating it."""
    if not _extension_package:
        raise UserInputError("The extension has not initialized its preferences")
    addon = context.preferences.addons.get(_extension_package)
    if addon is None or not addon.preferences.cache_directory.strip():
        raise UserInputError("Choose a cache directory in the BlenderTerrain preferences")
    path = Path(bpy.path.abspath(addon.preferences.cache_directory)).expanduser().resolve()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UserInputError(f"Cannot create the cache directory: {path}") from exc
    return path


def _job_from_properties(task_id: str, import_id: str, properties: Any) -> DiscoveryJob:
    try:
        region = RegionOfInterest.from_geojson_geometry(json.loads(properties.roi_geometry_json))
        local_paths = (
            _local_elevation_paths(properties.local_elevation_path)
            if properties.elevation_source == "LOCAL"
            else ()
        )
        local_imagery = (
            inspect_local_imagery(Path(bpy.path.abspath(properties.local_imagery_path)))
            if properties.elevation_source == "LOCAL" and properties.local_imagery_path.strip()
            else None
        )
        elevation_limit, imagery_limit = RESOURCE_PROFILES[properties.resource_profile]
        return DiscoveryJob(
            task_id=task_id,
            import_id=import_id,
            bounds=region.bounds,
            product=properties.product,
            elevation_resolution_metres=requested_elevation_resolution(properties),
            use_imagery=requested_imagery_options(properties)[0],
            imagery_gsd_metres=requested_imagery_options(properties)[1],
            manual_tile_rows=(
                properties.manual_tile_rows if properties.tiling_mode == "MANUAL" else None
            ),
            manual_tile_columns=(
                properties.manual_tile_columns if properties.tiling_mode == "MANUAL" else None
            ),
            region=region,
            local_elevation_paths=local_paths,
            local_imagery_path=(None if local_imagery is None else str(local_imagery.path)),
            local_imagery_bounds=(None if local_imagery is None else local_imagery.bounds),
            local_imagery_width=(None if local_imagery is None else local_imagery.width),
            local_imagery_height=(None if local_imagery is None else local_imagery.height),
            maximum_elevation_samples=elevation_limit,
            maximum_imagery_pixels=imagery_limit,
        )
    except (JobFormatError, json.JSONDecodeError, ValueError) as exc:
        raise UserInputError(f"Cannot create the discovery job: {exc}") from exc


def _local_elevation_paths(raw_path: str) -> tuple[str, ...]:
    return tuple(str(path) for path in resolve_local_elevation_paths(bpy.path.abspath(raw_path)))


def _scene_properties(scene_name: str) -> Any | None:
    scene = bpy.data.scenes.get(scene_name)
    return None if scene is None else scene.blender_terrain_roi


def _stop_orphaned_job(active: _ActiveJob) -> None:
    if active.process.poll() is None:
        request_cancellation(active.directory)
        active.process.terminate()
