#!/usr/bin/env python3
"""Run a live HTTP task smoke against a real Perdura runtime and model."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from perdura.contracts.dashboard.access import DEFAULT_DASHBOARD_PORT

DEFAULT_TASK_PROMPT = "Compute 2+2 and return only the single token 4."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create a real job/task through the HTTP API, run live model inference, "
            "and verify that the task returns 4."
        )
    )
    parser.add_argument(
        "--base-url",
        default=f"http://127.0.0.1:{DEFAULT_DASHBOARD_PORT}",
        help="Base URL of a running Perdura server.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override passed to /jobs/{job_id}/start.",
    )
    parser.add_argument(
        "--task",
        default=DEFAULT_TASK_PROMPT,
        help="Task description sent through the task creation API.",
    )
    parser.add_argument(
        "--job-name",
        default="live-api-smoke",
        help="Job display name.",
    )
    parser.add_argument(
        "--task-name",
        default="compute-2-plus-2",
        help="Task display name.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Maximum seconds to wait for the job to reach a terminal status.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds while waiting for job completion.",
    )
    parser.add_argument(
        "--spawn-server",
        action="store_true",
        help="Spawn `uv run perdura` before hitting the HTTP API.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_DASHBOARD_PORT,
        help="Port used when --spawn-server is enabled.",
    )
    parser.add_argument(
        "--instance-dir",
        type=Path,
        default=None,
        help="Optional PERDURA_INSTANCE_DIR used when spawning a server.",
    )
    parser.add_argument(
        "--server-start-timeout",
        type=float,
        default=60.0,
        help="Maximum seconds to wait for a spawned server to become reachable.",
    )
    return parser


def wait_for_server(base_url: str, timeout: float) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = httpx.get(f"{base_url}/ui-api/v1/jobs", timeout=2.0)
            response.raise_for_status()
            return
        except Exception as exc:
            last_error = str(exc)
            time.sleep(1.0)
    raise RuntimeError(
        f"Perdura server did not become ready within {timeout} seconds: {last_error}"
    )


def spawn_server(args: argparse.Namespace) -> tuple[subprocess.Popen[str], Path]:
    env = dict(os.environ)
    if args.instance_dir is not None:
        env["PERDURA_INSTANCE_DIR"] = str(args.instance_dir.resolve())
    base_url = f"http://127.0.0.1:{args.port}"
    log_file = Path(tempfile.mkdtemp(prefix="perdura-live-smoke-")) / "server.log"
    handle = log_file.open("w", encoding="utf-8")
    uv_executable = shutil.which("uv")
    if uv_executable is None:
        handle.close()
        raise RuntimeError(
            "task_api_live_smoke.spawn_server: uv executable is unavailable; name='uv'"
        )
    process = subprocess.Popen(
        [
            uv_executable,
            "run",
            "perdura",
            "--port",
            str(args.port),
        ],
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    handle.close()
    wait_for_server(base_url=base_url, timeout=args.server_start_timeout)
    return process, log_file


def terminate_server(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)


def create_job(client: httpx.Client, job_name: str) -> str:
    response = client.post(
        "/api/v1/jobs",
        json={"name": job_name, "goal": "Return 4 from one real model task."},
    )
    response.raise_for_status()
    payload = response.json()
    return str(payload["job_id"])


def create_task(client: httpx.Client, job_id: str, task_name: str, task: str) -> str:
    response = client.post(
        f"/api/v1/jobs/{job_id}/tasks",
        json={"name": task_name, "description": task, "priority": 1},
    )
    response.raise_for_status()
    payload = response.json()
    return str(payload["task_id"])


def start_job(
    client: httpx.Client, job_id: str, model_name: str | None
) -> dict[str, object]:
    payload: dict[str, object] = {}
    if model_name is not None:
        payload["model_name"] = model_name
    response = client.post(f"/api/v1/jobs/{job_id}/start", json=payload)
    response.raise_for_status()
    return dict(response.json())


def wait_for_job_completion(
    client: httpx.Client,
    job_id: str,
    timeout: float,
    poll_interval: float,
) -> dict[str, object]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}")
        response.raise_for_status()
        payload = dict(response.json())
        if payload["status"] in {"done", "failed", "cancelled"}:
            return payload
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Job {job_id} did not reach a terminal status within {timeout} seconds."
    )


def fetch_tasks(client: httpx.Client, job_id: str) -> list[dict[str, object]]:
    response = client.get(f"/ui-api/v1/jobs/{job_id}/tasks")
    response.raise_for_status()
    payload = response.json()
    return [dict(item) for item in payload]


def stringify_result(result: object) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, sort_keys=True)


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    base_url = args.base_url
    server_process: subprocess.Popen[str] | None = None
    log_file: Path | None = None
    if args.spawn_server:
        args.base_url = f"http://127.0.0.1:{args.port}"
        base_url = args.base_url
        server_process, log_file = spawn_server(args)

    summary: dict[str, object] = {
        "base_url": base_url,
        "spawned_server": args.spawn_server,
        "model_name": args.model,
        "job_name": args.job_name,
        "task_name": args.task_name,
        "task": args.task,
    }

    try:
        wait_for_server(base_url=base_url, timeout=args.server_start_timeout)
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            job_id = create_job(client, args.job_name)
            task_id = create_task(client, job_id, args.task_name, args.task)
            start_payload = start_job(client, job_id, args.model)
            final_job = wait_for_job_completion(
                client,
                job_id=job_id,
                timeout=args.timeout,
                poll_interval=args.poll_interval,
            )
            tasks = fetch_tasks(client, job_id)

        summary.update(
            {
                "job_id": job_id,
                "task_id": task_id,
                "start_payload": start_payload,
                "final_job": final_job,
                "tasks": tasks,
            }
        )

        result_text = stringify_result(final_job.get("result"))
        summary["result_text"] = result_text
        ok = final_job.get("status") == "done" and "4" in result_text
        summary["ok"] = ok
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    finally:
        if server_process is not None:
            terminate_server(server_process)
            if log_file is not None:
                print(
                    json.dumps(
                        {
                            "server_log": str(log_file),
                            "server_exit_code": server_process.returncode,
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )


if __name__ == "__main__":
    raise SystemExit(main())
