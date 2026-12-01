"""匿名遥测（Sentry）：唯一直接使用 sentry_sdk 的模块。

DSN 由资源作者在 interface.telemetry.sentry 提供；未配置、源码运行或调试版资源时不初始化。
"""

import logging
import os
import random
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import sentry_sdk
from sentry_sdk.integrations.argv import ArgvIntegration
from sentry_sdk.integrations.asyncio import AsyncioIntegration
from sentry_sdk.integrations.logging import (
    LoggingIntegration,
    ignore_logger_for_events,
)
from sentry_sdk.integrations.modules import ModulesIntegration
from sentry_sdk.traces import Span
from sentry_sdk.types import Event, Hint, SpanJSON

from backend.models.interface import InterfaceModel, SentryTelemetry
from backend.models.scheduler import TaskOptionValue

type BlockReason = Literal["no_dsn", "dev_build", "debug_resource"]

logger = logging.getLogger(__name__)

_DEBUG_VERSIONS = {"", "dev", "DEBUG_VERSION"}
# 这些阶段的错误文本含用户命令、命令输出或设备地址，只上报阶段名
_OPAQUE_FAILURE_STAGES = {"pretask", "device"}
_MAX_VALUE_LEN = 200
_MAX_OPTIONS_PER_TASK = 50
_MAX_SCREENSHOTS = 4
_MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
_LOG_TAIL_BYTES = 32 * 1024

_config: SentryTelemetry | None = None
_release = ""
_environment = "production"
_app_root = Path()
_debug_dir = Path()
_blocked_reason: BlockReason | None = "no_dsn"
_failure_rate = 1.0
_initialized = False
_lock = threading.Lock()
_current_run: "RunTrace | None" = None


def configure(interface: InterfaceModel, app_root: Path) -> None:
    global _config, _release, _environment, _app_root, _debug_dir
    global _blocked_reason, _failure_rate
    _app_root = app_root
    _debug_dir = app_root / "debug"
    sentry = interface.telemetry.sentry if interface.telemetry else None
    _config = sentry
    forced = os.environ.get("MWU_TELEMETRY_FORCE") == "1"
    if sentry is None or not sentry.dsn.strip():
        _blocked_reason = "no_dsn"
    elif "__compiled__" not in globals() and not forced:
        _blocked_reason = "dev_build"
    elif (interface.version or "") in _DEBUG_VERSIONS and not forced:
        _blocked_reason = "debug_resource"
    else:
        _blocked_reason = None

    version_file = app_root / "version"
    try:
        client_version = version_file.read_text(encoding="utf-8").strip() or "dev"
    except (OSError, UnicodeDecodeError):
        client_version = "dev"
    release = f"MWU@{client_version}+{interface.name}@{interface.version or 'unknown'}"
    _release = re.sub(r"[/\\\n\t]", "_", release)[:200]
    _environment = (sentry.environment if sentry else None) or "production"
    rate = sentry.failure_attachments_sample_rate if sentry else None
    _failure_rate = 1.0 if rate is None else rate


def apply_consent(enabled: bool) -> None:
    global _initialized
    with _lock:
        if enabled and _blocked_reason is None and not _initialized:
            try:
                _init()
            except Exception:
                # DSN 非法或 config/ 不可写时遥测不可用，但不能阻止启动或设置保存
                logger.exception("遥测初始化失败，本次运行不上报")
                sentry_sdk.get_client().close(timeout=0)
                return
            _initialized = True
        elif not enabled and _initialized:
            sentry_sdk.end_session()
            sentry_sdk.get_client().close(timeout=2.0)
            _initialized = False


def status() -> dict[str, Any]:
    return {
        "available": _blocked_reason is None,
        "blocked_reason": _blocked_reason,
        "enabled": _initialized,
    }


def shutdown() -> None:
    apply_consent(False)


def capture_exception(exc: BaseException, *, stage: str) -> None:
    if not _active():
        return
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("failure.stage", stage)
        sentry_sdk.capture_exception(exc)


def start_run(origin: str) -> "RunTrace | None":
    global _current_run
    if not _active():
        return None
    _current_run = RunTrace(origin)
    return _current_run


def trace_node(msg: str, details: dict[str, Any]) -> None:
    """记录 focus.trace 指定的节点结果；只取节点名与 task_id，不转发原始 details。"""
    run = _current_run
    if not _initialized or _config is None or _config.tracing is False or run is None:
        return
    run.node_result(msg, str(details.get("name", "")), str(details.get("task_id", "")))


def _active() -> bool:
    return _initialized


def _init() -> None:
    assert _config is not None
    sentry_sdk.init(
        dsn=_config.dsn,
        release=_release,
        environment=_environment,
        server_name="mwu",
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "stack_frame_variables": False,
            "frame_context_lines": 0,
        },
        max_request_body_size="never",
        auto_session_tracking=False,
        # 失败消息的调用栈只是遥测收尾线程本身，没有排查价值
        attach_stacktrace=False,
        traces_sampler=_traces_sampler,
        # 自动启用集成会按名称动态导入几十个模块；Nuitka 打包产物不含这些模块，导入失败会让 init 整体失败
        auto_enabling_integrations=False,
        # 日志只作为 breadcrumb；运行失败由 RunTrace 统一上报，避免重复事件
        integrations=[LoggingIntegration(level=None, event_level=None)],
        disabled_integrations=[ArgvIntegration, ModulesIntegration, AsyncioIntegration],
        before_send=_before_send,
        before_send_span=_before_send_span,
        shutdown_timeout=2,
    )
    # 运行失败日志带有前置命令/设备地址原文，失败由 RunTrace 以脱敏形式单独上报
    ignore_logger_for_events("backend.maa_worker.execution")
    sentry_sdk.set_user({"id": _install_id()})
    sentry_sdk.start_session(session_mode="application")


def _traces_sampler(ctx: dict[str, Any]) -> float:
    assert _config is not None
    if _config.tracing is False:
        return 0.0
    if ctx["transaction_context"].get("op") == "http.server":
        return 0.0
    rate = _config.traces_sample_rate
    return 1.0 if rate is None else rate


def _install_id() -> str:
    path = _app_root / "config" / "telemetry_id"
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{32}", existing):
            return existing
    new_id = uuid.uuid4().hex
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(new_id, encoding="utf-8")
    tmp.replace(path)
    return new_id


def _path_pattern(path: Path) -> str:
    forms = {str(path), path.as_posix()}
    return "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True))


def _scrub_text(text: str) -> str:
    text = re.sub(_path_pattern(_app_root), "<app>", text, flags=re.IGNORECASE)
    return re.sub(_path_pattern(Path.home()), "<home>", text, flags=re.IGNORECASE)


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _before_send(event: Event, _hint: Hint) -> Event:
    scrubbed: Event = _scrub(event)
    scrubbed.pop("server_name", None)
    scrubbed.get("contexts", {}).get("device", {}).pop("name", None)
    return scrubbed


def _before_send_span(span: SpanJSON, _hint: Hint) -> SpanJSON:
    span["name"] = _scrub_text(span["name"])
    attributes = _scrub(span.get("attributes", {}))
    # 根 span 自动附带 sys.argv，含安装路径与命令行参数
    attributes.pop("process.command_args", None)
    span["attributes"] = attributes
    return span


def summarize_options(
    values: dict[str, TaskOptionValue],
    interface: InterfaceModel,
) -> dict[str, Any]:
    """生成任务选项的脱敏摘要：密码字段丢弃，普通文本只记录是否填写。"""
    definitions = interface.option or {}
    summary: dict[str, Any] = {}
    for name, value in values.items():
        if len(summary) >= _MAX_OPTIONS_PER_TASK:
            break
        option = definitions.get(name)
        if name.startswith("_") or option is None:
            continue
        if option.type == "checkbox" and isinstance(value, list):
            summary[name] = ",".join(sorted(value))[:_MAX_VALUE_LEN]
        elif option.type == "hotkey" and isinstance(value, dict):
            summary[name] = {k: v[:_MAX_VALUE_LEN] for k, v in value.items()}
        elif option.type == "input" and isinstance(value, dict):
            fields: dict[str, str] = {}
            for case in option.inputs or []:
                if case.password or case.name not in value:
                    continue
                raw = value[case.name]
                if case.pipeline_type in ("int", "bool"):
                    fields[case.name] = raw[:_MAX_VALUE_LEN]
                else:
                    fields[case.name] = "filled" if raw else "empty"
            summary[name] = fields
        elif option.type == "scan_select" and isinstance(value, str):
            # 扫描得到的是用户目录下的文件名
            summary[name] = "filled" if value else "empty"
        elif isinstance(value, str):
            summary[name] = value[:_MAX_VALUE_LEN]
    return summary


def _option_attributes(summary: dict[str, Any]) -> dict[str, str]:
    """span 属性只接受基本类型，把选项摘要展平成 options.<name>[.<field>]。"""
    attributes: dict[str, str] = {}
    for name, value in summary.items():
        if isinstance(value, dict):
            for field, field_value in value.items():
                attributes[f"options.{name}.{field}"] = field_value
        else:
            attributes[f"options.{name}"] = value
    return attributes


class RunTrace:
    """一次整批运行的 span 树；根 span 不挂到 scope 上，任务线程与 sink 线程显式指定父 span。"""

    def __init__(self, origin: str):
        self._started = time.time()
        self._origin = origin
        self._lock = threading.Lock()
        self._root = sentry_sdk.start_span(
            name="mwu.run",
            attributes={"sentry.op": "mwu.run", "run.origin": origin},
            parent_span=None,
            active=False,
        )
        self._open_task: Span | None = None
        self._task_count = 0
        self._failed_task: str | None = None
        self._context: dict[str, str | None] = {}

    def set_context(
        self,
        *,
        controller_type: str | None,
        controller_name: str | None,
        resource: str,
    ) -> None:
        self._context = {
            "controller.type": controller_type,
            "controller.name": controller_name,
            "resource": resource,
        }
        self._root.set_attributes(
            {k: v for k, v in self._context.items() if v is not None}
        )

    def task_started(self, task_name: str, option_summary: dict[str, Any]) -> None:
        span = sentry_sdk.start_span(
            name=task_name,
            attributes={"sentry.op": "mwu.task", **_option_attributes(option_summary)},
            parent_span=self._root,
            active=False,
        )
        with self._lock:
            self._open_task = span
            self._task_count += 1

    def task_finished(self, task_name: str, succeeded: bool) -> None:
        with self._lock:
            self._end_open_task("succeeded" if succeeded else "failed")
            if not succeeded and self._failed_task is None:
                self._failed_task = task_name

    def fail_open_task(self) -> None:
        """任务循环抛异常时，把已开始未结束的任务记为失败。"""
        with self._lock:
            span = self._open_task
            if span is None:
                return
            self._end_open_task("failed")
            if self._failed_task is None:
                self._failed_task = span.name

    def _end_open_task(self, result: str) -> None:
        span = self._open_task
        if span is None:
            return
        span.set_attribute("task.result", result)
        span.status = "error" if result == "failed" else "ok"
        span.end()
        self._open_task = None

    def node_result(self, msg: str, name: str, task_id: str) -> None:
        span = sentry_sdk.start_span(
            name=msg,
            attributes={"sentry.op": "mwu.node", "node": name, "task_id": task_id},
            parent_span=self._root,
            active=False,
        )
        span.status = "error" if msg.endswith(".Failed") else "ok"
        span.end()

    def finish(self, status: str, error: str | None, *, stage: str | None) -> None:
        global _current_run
        try:
            self._finish(status, error, stage=stage)
        finally:
            if _current_run is self:
                _current_run = None

    def _finish(self, status: str, error: str | None, *, stage: str | None) -> None:
        with self._lock:
            # 停止打断的任务没有 task_finished
            self._end_open_task("cancelled")
            task_count = self._task_count
            failed_task = self._failed_task
        # MAA 任务 succeeded=False 不会让整批运行失败，但遥测按失败上报
        if status == "success" and failed_task is not None:
            status = "failed"
            stage = "task"
            error = f"任务未成功: {failed_task}"
        self._root.set_attributes({"task_count": task_count, "run.status": status})
        self._root.status = "error" if status == "failed" else "ok"
        self._root.end()
        if not _active() or status != "failed":
            return
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("run.origin", self._origin)
            scope.set_tag("run.status", status)
            for key, value in self._context.items():
                scope.set_tag(key, value)
            failure_stage = stage or "task"
            scope.set_tag("failure.stage", failure_stage)
            scope.fingerprint = [
                "mwu.run.failed",
                failure_stage,
                failed_task or "-",
            ]
            if failure_stage == "task" and random.random() < _failure_rate:
                try:
                    self._attach_failure_files(scope)
                except OSError as exc:
                    logger.warning("遥测附件读取失败: %s", exc)
            if failure_stage in _OPAQUE_FAILURE_STAGES:
                message = f"Run failed at {failure_stage}"
            else:
                message = f"Run failed: {error or 'unknown'}"
            sentry_sdk.capture_message(message[:500], level="error")

    def _attach_failure_files(self, scope: sentry_sdk.Scope) -> None:
        on_error = _debug_dir / "on_error"
        if on_error.is_dir():
            shots = [
                p
                for p in on_error.iterdir()
                if p.suffix.lower() in (".png", ".jpg")
                and p.stat().st_mtime >= self._started
                and p.stat().st_size <= _MAX_SCREENSHOT_BYTES
            ]
            shots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for shot in shots[:_MAX_SCREENSHOTS]:
                scope.add_attachment(bytes=shot.read_bytes(), filename=shot.name)
        log_file = _debug_dir / "maafw.log"
        if log_file.is_file():
            with log_file.open("rb") as f:
                f.seek(max(0, log_file.stat().st_size - _LOG_TAIL_BYTES))
                tail = f.read()
            scope.add_attachment(bytes=tail, filename="maafw.log")
