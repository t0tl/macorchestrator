from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from macsimworker.config import WorkerConfig
from macsimworker.controller import WorkerController

from .agent_client import is_transport_error, post_ack, post_lease_heartbeat, post_report
from .config import AgentConfig
from .models import JobType


@dataclass
class _RunningJob:
    job_id: str
    lease_id: str
    job_type: JobType
    duration_minutes: int = 60
    cancel_requested: bool = False
    payload: Dict[str, Any] = field(default_factory=dict)
    done_event: threading.Event = field(default_factory=threading.Event)


class MacNodeAgent:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.worker_config = WorkerConfig.from_env_file(config.worker_env_file)
        self.controller = WorkerController(self.worker_config)
        self.state_lock = threading.Lock()
        self.current_job: Optional[_RunningJob] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._stop = threading.Event()

    def start(self) -> None:
        self._register_node()
        threading.Thread(target=self._report_loop, daemon=True).start()
        handler = self._build_handler()
        self._server = ThreadingHTTPServer((self.config.host, self.config.port), handler)
        self._server.agent = self
        self._server.serve_forever()

    def shutdown(self) -> None:
        self._stop.set()
        if self._server:
            self._server.shutdown()

    def _build_handler(self):
        outer = self

        class _AgentHandler(BaseHTTPRequestHandler):
            def do_POST(self_non):
                if self_non.path == "/agent/assign":
                    self_non._handle_assign()
                elif self_non.path == "/agent/cancel":
                    self_non._handle_cancel()
                elif self_non.path == "/agent/status":
                    self_non.send_json(200, outer._status())
                elif self_non.path == "/agent/cancel_all":
                    outer._cancel_all()
                    self_non.send_json(200, {"canceled": True})
                else:
                    self_non.send_json(404, {"error": "unknown path"})

            def log_message(self_non, format: str, *args):
                return

            def _json(self_non) -> Dict[str, Any]:
                length = int(self_non.headers.get("Content-Length", "0") or 0)
                if length == 0:
                    return {}
                raw = self_non.rfile.read(length)
                return json.loads(raw.decode("utf-8")) if raw else {}

            def send_json(self_non, status: int, payload: Dict[str, Any]) -> None:
                data = json.dumps(payload, sort_keys=True).encode("utf-8")
                self_non.send_response(status)
                self_non.send_header("Content-Type", "application/json")
                self_non.send_header("Content-Length", str(len(data)))
                self_non.end_headers()
                self_non.wfile.write(data)

            def _handle_assign(self_non):
                payload = self_non._json()
                lease_id = payload.get("lease_id")
                job_id = payload.get("job_id")
                job_type_value = payload.get("type", "build")
                duration_minutes = payload.get("duration_minutes")
                if not lease_id or not job_id:
                    self_non.send_json(400, {"error": "job_id and lease_id are required"})
                    return
                try:
                    duration_minutes = int(duration_minutes)
                except (TypeError, ValueError):
                    duration_minutes = 60

                try:
                    job_type = JobType(job_type_value)
                except ValueError:
                    self_non.send_json(400, {"error": f"invalid job type {job_type_value}"})
                    return

                with outer.state_lock:
                    if outer.current_job is not None:
                        self_non.send_json(409, {"error": "agent is busy"})
                        return
                    outer.current_job = _RunningJob(
                        job_id=job_id,
                        lease_id=lease_id,
                        job_type=job_type,
                        duration_minutes=max(1, duration_minutes),
                        payload=dict(payload),
                    )

                threading.Thread(
                    target=outer._run_job,
                    args=(outer.current_job,),
                    daemon=True,
                ).start()
                self_non.send_json(202, {"accepted": True, "lease_id": lease_id})

            def _handle_cancel(self_non):
                payload = self_non._json()
                lease_id = payload.get("lease_id")
                if not lease_id:
                    self_non.send_json(400, {"error": "lease_id required"})
                    return
                canceled = outer._request_cancel(lease_id)
                self_non.send_json(200, {"canceled": canceled})

        return _AgentHandler

    def _status(self) -> Dict[str, Any]:
        with self.state_lock:
            if self.current_job is None:
                return {"state": "idle"}
            return {
                "state": "busy",
                "job_id": self.current_job.job_id,
                "lease_id": self.current_job.lease_id,
                "job_type": self.current_job.job_type.value,
                "duration_minutes": self.current_job.duration_minutes,
                "cancel_requested": self.current_job.cancel_requested,
            }

    def _request_cancel(self, lease_id: str) -> bool:
        with self.state_lock:
            if not self.current_job or self.current_job.lease_id != lease_id:
                return False
            self.current_job.cancel_requested = True
            return True

    def _cancel_all(self) -> None:
        with self.state_lock:
            if self.current_job:
                self.current_job.cancel_requested = True

    def _run_job(self, running_job: _RunningJob) -> None:
        heartbeat_interval = max(5, int(self.config.report_interval_seconds) // 2)
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(running_job, heartbeat_interval),
            daemon=True,
        )
        heartbeat.start()

        result = {
            "lease_id": running_job.lease_id,
            "job_id": running_job.job_id,
            "type": running_job.job_type.value,
        }
        final_status = "completed"
        try:
            result["status"] = "running"
            self._heartbeat(running_job.lease_id, "running", {"status": "running", "phase": "started", **result})

            if running_job.cancel_requested:
                final_status = "canceled"
                raise RuntimeError("canceled before execution")

            if running_job.job_type == JobType.BUILD:
                build = self.controller.build()
                result.update(build)

            elif running_job.job_type in {JobType.SIMULATOR_TEST, JobType.INTERACTIVE}:
                sim = self.controller.recreate_sim(ignore_existing=True)
                build = self.controller.build()
                installed = self.controller.install()
                launched = self.controller.launch()
                result.update(
                    {
                        "sim_udid": sim.get("sim_udid"),
                        "sim_created": sim.get("created", False),
                        "app_path": build.get("app_path"),
                        "installed": installed,
                        "launched": launched,
                    }
                )

                if running_job.job_type == JobType.INTERACTIVE:
                    self._hold_interactive(running_job)
            else:
                raise ValueError("unsupported job type")

            if running_job.cancel_requested:
                final_status = "canceled"
        except Exception as exc:
            if str(exc) == "canceled before execution":
                final_status = "canceled"
            else:
                final_status = "failed"
                result["error"] = str(exc)
        finally:
            running_job.done_event.set()
            heartbeat.join(timeout=2)

            if final_status == "canceled":
                result["status"] = "canceled"
            elif final_status == "failed":
                result["status"] = "failed"
            else:
                result["status"] = "completed"

            if final_status == "completed" and running_job.cancel_requested:
                result["status"] = "canceled"
            self._heartbeat(running_job.lease_id, result["status"], result)

            with self.state_lock:
                self.current_job = None

    def _heartbeat_loop(self, running_job: _RunningJob, interval: int) -> None:
        if interval <= 0:
            interval = 5
        while not running_job.done_event.wait(interval):
            self._heartbeat(
                running_job.lease_id,
                "running",
                {
                    "status": "running",
                    "job_id": running_job.job_id,
                    "job_type": running_job.job_type.value,
                    "phase": "in_progress",
                    "cancel_requested": running_job.cancel_requested,
                },
            )

    def _hold_interactive(self, running_job: _RunningJob) -> None:
        remaining = max(int(running_job.duration_minutes), 1) * 60
        while remaining > 0 and not running_job.cancel_requested and not running_job.done_event.is_set():
            time.sleep(min(10, remaining))
            remaining -= min(10, remaining)

    def _heartbeat(self, lease_id: str, status: str, payload: Dict[str, Any]) -> None:
        if not self.config.orchestrator_url:
            return
        try:
            payload = dict(payload)
            payload.setdefault("status", status)
            post_lease_heartbeat(
                self.config.agent_id,
                self.config.orchestrator_url,
                lease_id,
                payload,
                secret=self.config.agent_secret,
            )
        except Exception as exc:
            if is_transport_error(exc):
                return

    def _register_node(self) -> None:
        payload = {
            "provider": self.config.provider,
            "provider_instance_id": self.config.provider_instance_id,
            "region": self.config.region,
            "zone": self.config.zone,
            "hostname": self.config.hostname,
            "agent_url": self._url(),
            "status": "READY",
            "labels": self.config.labels,
            "xcode_versions": self.config.xcode_versions,
            "runtime_support": self.config.runtime_support,
            "supports_screen_share": self.config.supports_screen_share,
            "static_or_ephemeral": self.config.provider == "local",
            "provider_state": "READY",
            "available_slots": self.config.available_slots,
            "screen_share_url": self.config.screen_share_url,
        }
        try:
            post_ack(self.config.agent_id, self.config.orchestrator_url, payload, secret=self.config.agent_secret)
        except Exception as exc:
            if is_transport_error(exc):
                return

    def _report_loop(self) -> None:
        while not self._stop.is_set():
            self._report()
            if self._stop.wait(self.config.report_interval_seconds):
                break

    def _report(self) -> None:
        with self.state_lock:
            status = "busy" if self.current_job else "ready"
            current_job = self.current_job
        payload = {
            "provider": self.config.provider,
            "provider_instance_id": self.config.provider_instance_id,
            "region": self.config.region,
            "zone": self.config.zone,
            "hostname": self.config.hostname,
            "agent_url": self._url(),
            "status": "READY" if status == "ready" else "BUSY",
            "labels": self.config.labels,
            "xcode_versions": self.config.xcode_versions,
            "runtime_support": self.config.runtime_support,
            "supports_screen_share": self.config.supports_screen_share,
            "static_or_ephemeral": self.config.provider == "local",
            "provider_state": "READY",
            "available_slots": self.config.available_slots,
            "screen_share_url": self.config.screen_share_url,
        }
        if current_job:
            payload["current_lease_id"] = current_job.lease_id
            payload["current_job_id"] = current_job.job_id
        try:
            post_report(self.config.agent_id, self.config.orchestrator_url, payload, secret=self.config.agent_secret)
        except Exception as exc:
            if is_transport_error(exc):
                return

    def _url(self) -> str:
        return f"http://{self.config.host}:{self.config.port}"


# Keep this import only for developer convenience; avoid flake noise on unused.
__all__ = ["MacNodeAgent"]


def build_agent_payload_from_node(controller_status: Dict[str, Any]) -> Dict[str, Any]:
    return controller_status
