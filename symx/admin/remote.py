from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from google.cloud.storage import Client
from pydantic import TypeAdapter, ValidationError

from symx.admin import gh_workflows
from symx.admin.actions import (
    AdminStore,
    ApplyBatchRequest,
    ApplyBatchResult,
    ApplyBatchStatus,
    WorkerDispatchResult,
    WorkerDispatchStatus,
    worker_workflow_for_action,
)
from symx.admin.apply import AdminApplyValidationError, apply_request_to_ipsw_db, apply_request_to_ota_meta
from symx.gcs import parse_gcs_url
from symx.ipsw.model import IpswArtifactDb
from symx.ipsw.storage.gcs import ipsw_meta_store
from symx.ota.model import OtaArtifact
from symx.ota.storage.gcs import ota_meta_store
from symx.versioned_store import StaleGenerationError, VersionedBucket

StatusCallback = Callable[[str], None]
_WORKFLOW_RUNS = TypeAdapter(list[dict[str, object]])


class AdminRemoteApplyError(RuntimeError):
    pass


def execute_apply_request(
    storage: str,
    request: ApplyBatchRequest,
    status_callback: StatusCallback | None = None,
) -> ApplyBatchResult:
    try:
        bucket = _bucket_for_storage(storage)
        if request.store == AdminStore.IPSW:

            def _apply_ipsw(ipsw_db: IpswArtifactDb) -> int:
                _status(status_callback, f"Remote {request.store.value} generation is {request.base_generation}.")
                count = apply_request_to_ipsw_db(ipsw_db, request)
                _status(
                    status_callback,
                    f"Uploading updated {request.store.value} meta-data with generation match {request.base_generation}…",
                )
                return count

            _, applied_count = ipsw_meta_store(bucket).compare_and_swap(request.base_generation, _apply_ipsw)
        else:

            def _apply_ota(ota_meta: dict[str, OtaArtifact]) -> int:
                _status(status_callback, f"Remote {request.store.value} generation is {request.base_generation}.")
                count = apply_request_to_ota_meta(ota_meta, request)
                _status(
                    status_callback,
                    f"Uploading updated {request.store.value} meta-data with generation match {request.base_generation}…",
                )
                return count

            _, applied_count = ota_meta_store(bucket).compare_and_swap(request.base_generation, _apply_ota)
    except StaleGenerationError as exc:
        _status(status_callback, f"Remote {request.store.value} generation is {exc.actual_generation}.")
        return _result(
            request,
            status=ApplyBatchStatus.STALE_GENERATION,
            remote_generation=exc.actual_generation,
            applied_count=0,
            message=(
                f"Refusing to apply against stale generation: local={request.base_generation}, "
                f"remote={exc.actual_generation}"
            ),
        )
    except AdminApplyValidationError as exc:
        return _result(
            request,
            status=ApplyBatchStatus.VALIDATION_FAILED,
            remote_generation=request.base_generation,
            applied_count=0,
            message=str(exc),
        )
    except Exception as exc:  # pragma: no cover - defensive guard around remote execution
        return _result(
            request,
            status=ApplyBatchStatus.INTERNAL_ERROR,
            remote_generation=request.base_generation,
            applied_count=0,
            message=str(exc),
        )

    worker = ensure_worker_running(request, status_callback=status_callback)
    status = ApplyBatchStatus.APPLIED
    message = f"Applied {request.action.value} to {applied_count} {request.store.value} rows."
    if worker.status == WorkerDispatchStatus.DISPATCH_FAILED:
        status = ApplyBatchStatus.APPLIED_WITH_WORKER_WARNING
        message = f"{message} Worker dispatch warning: {worker.detail or 'unknown gh error'}"

    return _result(
        request,
        status=status,
        remote_generation=request.base_generation,
        applied_count=applied_count,
        message=message,
        worker=worker,
    )


def ensure_worker_running(
    request: ApplyBatchRequest,
    status_callback: StatusCallback | None = None,
) -> WorkerDispatchResult:
    workflow = worker_workflow_for_action(request.store, request.action)
    _status(status_callback, f"Checking whether {workflow} is already running…")

    try:
        runs = _list_workflow_runs(workflow)
    except AdminRemoteApplyError as exc:
        return WorkerDispatchResult(workflow=workflow, status=WorkerDispatchStatus.DISPATCH_FAILED, detail=str(exc))

    active_run = next((run for run in runs if run.get("status") != "completed"), None)
    if active_run is not None:
        detail = f"already running: {active_run.get('url') or active_run.get('databaseId') or workflow}"
        _status(status_callback, f"{workflow} is already running.")
        return WorkerDispatchResult(workflow=workflow, status=WorkerDispatchStatus.ALREADY_RUNNING, detail=detail)

    _status(status_callback, f"Dispatching {workflow}…")
    try:
        gh_workflows.run_gh_command(["workflow", "run", workflow], AdminRemoteApplyError)
    except AdminRemoteApplyError as exc:
        return WorkerDispatchResult(workflow=workflow, status=WorkerDispatchStatus.DISPATCH_FAILED, detail=str(exc))

    return WorkerDispatchResult(workflow=workflow, status=WorkerDispatchStatus.DISPATCHED, detail="dispatched")


def write_apply_result(result_path: Path, result: ApplyBatchResult) -> None:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(result.to_json() + "\n")


def append_apply_summary(summary_path: Path | None, result: ApplyBatchResult) -> None:
    if summary_path is None:
        return
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Admin apply: {result.status.value}",
        "",
        f"- store: `{result.store.value}`",
        f"- action: `{result.action.value}`",
        f"- snapshot: `{result.snapshot_id}`",
        f"- base generation: `{result.base_generation}`",
        f"- remote generation: `{result.remote_generation}`",
        f"- applied count: `{result.applied_count}`",
        f"- reason: {result.reason}",
        f"- message: {result.message}",
    ]
    if result.worker is not None:
        lines.extend(
            [
                f"- worker workflow: `{result.worker.workflow}`",
                f"- worker status: `{result.worker.status.value}`",
                f"- worker detail: {result.worker.detail or '—'}",
            ]
        )
    existing_prefix = "\n" if summary_path.exists() and summary_path.stat().st_size > 0 else ""
    with summary_path.open("a", encoding="utf-8") as summary_file:
        summary_file.write(existing_prefix)
        summary_file.write("\n".join(lines) + "\n")


def _bucket_for_storage(storage: str) -> VersionedBucket:
    uri = parse_gcs_url(storage)
    if uri is None or uri.hostname is None:
        raise AdminRemoteApplyError("Unsupported or invalid GCS storage URI")
    client = Client(project=uri.username)
    return client.bucket(uri.hostname)


def _list_workflow_runs(workflow: str, limit: int = 10) -> list[dict[str, object]]:
    result = gh_workflows.run_gh_command(
        [
            "run",
            "list",
            "--workflow",
            workflow,
            "--limit",
            str(limit),
            "--json",
            "databaseId,status,url",
        ],
        AdminRemoteApplyError,
    )
    try:
        return _WORKFLOW_RUNS.validate_json(result.stdout)
    except ValidationError as error:
        raise AdminRemoteApplyError(f"Unexpected workflow run payload for {workflow}") from error


def _result(
    request: ApplyBatchRequest,
    *,
    status: ApplyBatchStatus,
    remote_generation: int,
    applied_count: int,
    message: str,
    worker: WorkerDispatchResult | None = None,
) -> ApplyBatchResult:
    return ApplyBatchResult(
        status=status,
        store=request.store,
        action=request.action,
        snapshot_id=request.snapshot_id,
        base_generation=request.base_generation,
        remote_generation=remote_generation,
        targets=request.targets,
        reason=request.reason,
        applied_count=applied_count,
        message=message,
        worker=worker,
    )


def _status(status_callback: StatusCallback | None, message: str) -> None:
    if status_callback is not None:
        status_callback(message)
