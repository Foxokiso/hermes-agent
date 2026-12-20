#!/usr/bin/env python3
"""Submit ComfyUI API-format jobs to a Colab GPU through Google Drive, then wait.

The Colab notebook (hermes-comfy-colab-gateway) watches ``MyDrive/AI-jobs/``,
runs each ``<job>.json`` on its local ComfyUI, copies images to
``MyDrive/AI-outputs/<job>_<filename>`` and moves the job file to
``AI-jobs/_done/`` or ``AI-jobs/_failed/``. This script is the local half:

    colab_drive.py status
    colab_drive.py submit workflow_api.json --set 6.text="a fox" --set 3.seed=random
    colab_drive.py wait <job> --out ./outputs
    colab_drive.py run workflow_api.json --set 3.seed=random --out ./outputs

Every command prints one JSON object on stdout. Exit codes: 0 ok, 1 usage or
auth error, 2 job failed on Colab, 3 timed out waiting.

Stdlib only. Auth is an OAuth refresh-token file (client_id, client_secret,
refresh_token), the same file the gateway's ``gateway.py`` uses.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

DEFAULT_TOKEN = Path.home() / ".google_drive_token.json"
JOBS = "AI-jobs"
OUTPUTS = "AI-outputs"
DONE = "_done"
FAILED = "_failed"
HEARTBEAT = "comfyui_worker_heartbeat.txt"
FOLDER_MIME = "application/vnd.google-apps.folder"
COLAB_URL = (
    "https://colab.research.google.com/github/Foxokiso/"
    "hermes-comfy-colab-gateway/blob/main/COMFYUI_GAY621_A100.ipynb"
)
JOB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")
STALE_HEARTBEAT_S = 120


class GatewayError(Exception):
    """A user-facing failure with an exit code."""

    def __init__(self, message: str, code: int = 1, **details: Any):
        super().__init__(message)
        self.code = code
        self.details = details


# ---------------------------------------------------------------------------
# Drive client
# ---------------------------------------------------------------------------

Transport = Callable[[urllib.request.Request, float], bytes]


def _urlopen(req: urllib.request.Request, timeout: float) -> bytes:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class Drive:
    """Minimal Drive v3 client. ``transport`` is swappable for tests."""

    API = "https://www.googleapis.com"

    def __init__(self, token_file: Path, transport: Transport = _urlopen):
        self.token_file = Path(token_file).expanduser()
        self.transport = transport
        self._token: str | None = None
        self._folders: dict[tuple[str, str], str] = {}

    # -- auth ---------------------------------------------------------------
    def token(self) -> str:
        if self._token:
            return self._token
        if not self.token_file.is_file():
            raise GatewayError(
                f"Drive token file not found: {self.token_file}. "
                "Create it with the gateway's google_drive_auth flow first."
            )
        try:
            data = json.loads(self.token_file.read_text(encoding="utf-8-sig"))
            body = urllib.parse.urlencode({
                "client_id": data["client_id"],
                "client_secret": data["client_secret"],
                "refresh_token": data["refresh_token"],
                "grant_type": "refresh_token",
            }).encode()
        except (ValueError, KeyError) as exc:
            raise GatewayError(f"Drive token file is not usable: {exc}") from exc
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            self._token = json.loads(self.transport(req, 20))["access_token"]
        except urllib.error.HTTPError as exc:
            raise GatewayError(
                f"Drive token refresh failed (HTTP {exc.code}). "
                "The refresh token may be revoked; re-run the auth flow."
            ) from exc
        return self._token

    # -- low level ----------------------------------------------------------
    def request(self, path: str, *, method: str = "GET", body: bytes | None = None,
                content_type: str | None = None, timeout: float = 60,
                raw: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self.token()}"}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(self.API + path, data=body, method=method, headers=headers)
        last: Exception | None = None
        for attempt in range(3):
            try:
                data = self.transport(req, timeout)
                if raw:
                    return data
                return json.loads(data) if data else {}
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    last = exc
                    time.sleep(2 ** attempt)
                    continue
                raise GatewayError(f"Drive API {method} {path.split('?')[0]} -> HTTP {exc.code}") from exc
            except urllib.error.URLError as exc:
                last = exc
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
        raise GatewayError(f"Drive API unreachable: {last}")

    def list(self, query: str, *, fields: str = "files(id,name,size,modifiedTime)",
             order: str = "modifiedTime desc", page_size: int = 100) -> list[dict]:
        params = urllib.parse.urlencode({
            "q": query, "fields": fields, "orderBy": order, "pageSize": page_size,
        })
        return self.request(f"/drive/v3/files?{params}").get("files") or []

    # -- helpers ------------------------------------------------------------
    def folder(self, name: str, parent: str = "root") -> str:
        key = (parent, name)
        if key in self._folders:
            return self._folders[key]
        q = (f"name = '{_q(name)}' and mimeType = '{FOLDER_MIME}' "
             f"and '{_q(parent)}' in parents and trashed = false")
        files = self.list(q, fields="files(id,name)", order="name", page_size=5)
        if not files:
            where = "My Drive" if parent == "root" else parent
            raise GatewayError(
                f"Drive folder '{name}' not found in {where}. Run the Colab notebook once; "
                "its Drive cell creates AI-jobs/ and AI-outputs/."
            )
        self._folders[key] = files[0]["id"]
        return files[0]["id"]

    def find(self, name: str, parent: str) -> dict | None:
        files = self.list(f"name = '{_q(name)}' and '{_q(parent)}' in parents and trashed = false",
                          page_size=5)
        return files[0] if files else None

    def upload_json(self, name: str, parent: str, payload: bytes) -> dict:
        boundary = "hermes_colab_drive_" + secrets.token_hex(8)
        meta = json.dumps({"name": name, "parents": [parent]}).encode()
        body = b"".join([
            b"--", boundary.encode(), b"\r\n",
            b"Content-Type: application/json; charset=UTF-8\r\n\r\n", meta, b"\r\n",
            b"--", boundary.encode(), b"\r\n",
            b"Content-Type: application/json\r\n\r\n", payload, b"\r\n",
            b"--", boundary.encode(), b"--",
        ])
        return self.request(
            "/upload/drive/v3/files?uploadType=multipart&fields=id,name",
            method="POST", body=body,
            content_type=f"multipart/related; boundary={boundary}", timeout=120,
        )

    def download(self, file_id: str) -> bytes:
        return self.request(f"/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media",
                            raw=True, timeout=300)


def _q(value: str) -> str:
    """Escape a value for a Drive ``q`` string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


# ---------------------------------------------------------------------------
# Workflow handling
# ---------------------------------------------------------------------------

def load_workflow(path: Path) -> dict:
    if not path.is_file():
        raise GatewayError(f"workflow not found: {path}")
    try:
        wf = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise GatewayError(f"workflow is not valid JSON: {exc}") from exc
    if isinstance(wf, dict) and "nodes" in wf and "links" in wf:
        raise GatewayError(
            "workflow is in editor format. In ComfyUI use Workflow -> Export (API) "
            "so every node has a class_type."
        )
    if isinstance(wf, dict) and isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]  # tolerate a saved /prompt request body
    if not isinstance(wf, dict) or not any(
        isinstance(v, dict) and "class_type" in v for v in wf.values()
    ):
        raise GatewayError("workflow is not ComfyUI API format (no node has class_type)")
    return wf


def _parse_value(raw: str) -> Any:
    if raw == "random":
        return random.randint(0, 2**48)
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def apply_overrides(wf: dict, sets: list[str]) -> list[dict]:
    """Apply ``NODE.INPUT=VALUE`` overrides in place; return what changed.

    VALUE is parsed as JSON when it parses (numbers, booleans, lists) and kept as
    a string otherwise. ``random`` picks a fresh seed.
    """
    applied = []
    for spec in sets:
        target, sep, raw = spec.partition("=")
        node_id, dot, field = target.partition(".")
        if not sep or not dot or not node_id or not field:
            raise GatewayError(f"--set expects NODE.INPUT=VALUE, got {spec!r}")
        node = wf.get(node_id)
        if not isinstance(node, dict) or "class_type" not in node:
            raise GatewayError(f"--set {spec!r}: node {node_id!r} is not in the workflow")
        inputs = node.setdefault("inputs", {})
        if field not in inputs:
            known = ", ".join(sorted(inputs)) or "none"
            raise GatewayError(
                f"--set {spec!r}: {node['class_type']} node {node_id} has no input "
                f"{field!r} (inputs: {known})"
            )
        if isinstance(inputs[field], list):
            raise GatewayError(
                f"--set {spec!r}: {node_id}.{field} is a link to another node; "
                "set the source node's input instead"
            )
        value = _parse_value(raw)
        inputs[field] = value
        applied.append({"node": node_id, "class_type": node["class_type"],
                        "input": field, "value": value})
    return applied


def make_job_name(prefix: str) -> str:
    prefix = re.sub(r"[^A-Za-z0-9_-]+", "-", prefix).strip("-_")[:40] or "hermes"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{secrets.token_hex(3)}"


def _check_job(job: str) -> str:
    job = job.removesuffix(".json")
    if not JOB_RE.match(job):
        raise GatewayError(f"job name {job!r} must match {JOB_RE.pattern}")
    return job


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def heartbeat(drive: Drive) -> dict:
    files = drive.list(f"name = '{HEARTBEAT}' and 'root' in parents and trashed = false",
                       page_size=1)
    if not files:
        return {"worker": "unknown", "heartbeat": None,
                "hint": "No heartbeat file. Open Colab, connect the A100 and run all cells."}
    f = files[0]
    when = _parse_time(f.get("modifiedTime"))
    age = (datetime.now(UTC) - when).total_seconds() if when else None
    alive = age is not None and age <= STALE_HEARTBEAT_S
    out = {"worker": "alive" if alive else "stale", "heartbeat": f.get("modifiedTime"),
           "heartbeat_age_s": None if age is None else int(age)}
    if not alive:
        out["hint"] = ("The Colab watch cell is not running (runtime idle, disconnected or "
                       f"stopped). Reopen {COLAB_URL} and run all.")
    return out


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def cmd_status(drive: Drive, _args) -> dict:
    about = drive.request("/drive/v3/about?fields=user(emailAddress)")
    jobs = drive.folder(JOBS)
    pending = drive.list(f"'{jobs}' in parents and mimeType != '{FOLDER_MIME}' "
                         "and trashed = false", fields="files(name)")
    out = {"ok": True, "drive_account": (about.get("user") or {}).get("emailAddress"),
           "pending_jobs": sorted(f["name"] for f in pending if f["name"].endswith(".json")),
           "colab_url": COLAB_URL}
    out.update(heartbeat(drive))
    return out


def cmd_submit(drive: Drive, args) -> dict:
    wf = load_workflow(Path(args.workflow).expanduser())
    applied = apply_overrides(wf, args.set or [])
    job = _check_job(args.job) if args.job else make_job_name(args.prefix or Path(args.workflow).stem)
    jobs = drive.folder(JOBS)
    if drive.find(f"{job}.json", jobs):
        raise GatewayError(f"a pending job named {job} already exists in {JOBS}/")
    meta = drive.upload_json(f"{job}.json", jobs, json.dumps(wf, indent=1).encode())
    return {"ok": True, "job": job, "file_id": meta.get("id"), "overrides": applied,
            "next": f"colab_drive.py wait {job}"}


def _list_outputs(drive: Drive, outputs: str, job: str) -> list[dict]:
    files = drive.list(f"name contains '{_q(job)}_' and '{outputs}' in parents "
                       "and trashed = false", order="name")
    # `contains` is a word-prefix match on Drive; keep exact-prefix only.
    return [f for f in files if f.get("name", "").startswith(job + "_")]


def _safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name
    return name if name not in ("", ".", "..") else "output.bin"


def cmd_wait(drive: Drive, args, *, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic) -> dict:
    job = _check_job(args.job)
    jobs = drive.folder(JOBS)
    outputs = drive.folder(OUTPUTS)
    done_dir = drive.folder(DONE, jobs)
    failed_dir = drive.folder(FAILED, jobs)
    out_dir = Path(args.out).expanduser() if args.out else None
    start = clock()
    state = "pending"
    files: list[dict] = []
    while True:
        if drive.find(f"{job}.json", failed_dir):
            raise GatewayError(
                f"job {job} failed on Colab (moved to {JOBS}/{FAILED}/). The notebook's "
                "job cell output has the ComfyUI error; check node names and model files.",
                code=2, job=job, state="failed",
            )
        finished = drive.find(f"{job}.json", done_dir) is not None
        files = _list_outputs(drive, outputs, job)
        if finished:
            state = "done"
            break
        if drive.find(f"{job}.json", jobs) is None and not files:
            state = "picked_up"  # job left AI-jobs/, run in progress
        if clock() - start >= args.timeout:
            hb = heartbeat(drive)
            raise GatewayError(
                f"timed out after {args.timeout}s waiting for {job} (state: {state}).",
                code=3, job=job, state=state, outputs_so_far=[f["name"] for f in files], **hb,
            )
        sleep(args.poll)

    saved = []
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            dest = out_dir / _safe_name(f["name"])
            dest.write_bytes(drive.download(f["id"]))
            saved.append(str(dest))
    result = {"ok": True, "job": job, "state": state,
              "outputs": [{"name": f["name"], "id": f["id"], "size": f.get("size")} for f in files],
              "saved": saved, "waited_s": int(clock() - start)}
    if not files:
        result["note"] = ("job finished with no images. The notebook copies only image "
                          "outputs (SaveImage); video/audio nodes are not returned.")
    return result


def cmd_run(drive: Drive, args) -> dict:
    sub = cmd_submit(drive, args)
    args.job = sub["job"]
    res = cmd_wait(drive, args)
    res["overrides"] = sub["overrides"]
    return res


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ComfyUI jobs -> Google Drive -> Colab GPU")
    p.add_argument("--token", default=str(DEFAULT_TOKEN),
                   help="OAuth refresh-token JSON (default: ~/.google_drive_token.json)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Drive account, pending jobs, Colab worker heartbeat")

    def add_submit(sp):
        sp.add_argument("workflow", help="ComfyUI API-format workflow JSON")
        sp.add_argument("--set", action="append", metavar="NODE.INPUT=VALUE",
                        help="override a node input; repeatable; VALUE 'random' = new seed")
        sp.add_argument("--prefix", default="", help="job-name prefix (default: file stem)")
        sp.add_argument("--job", default="", help="exact job name instead of a generated one")

    def add_wait(sp):
        sp.add_argument("--out", default="", help="download outputs into this directory")
        sp.add_argument("--timeout", type=int, default=900, help="seconds (default 900)")
        sp.add_argument("--poll", type=float, default=10, help="seconds between checks")

    add_submit(sub.add_parser("submit", help="upload a job to AI-jobs/"))
    sw = sub.add_parser("wait", help="wait for a job's outputs")
    sw.add_argument("job")
    add_wait(sw)
    sr = sub.add_parser("run", help="submit, then wait")
    add_submit(sr)
    add_wait(sr)
    return p


COMMANDS = {"status": cmd_status, "submit": cmd_submit, "wait": cmd_wait, "run": cmd_run}


def main(argv: list[str] | None = None, transport: Transport = _urlopen) -> int:
    args = build_parser().parse_args(argv)
    drive = Drive(Path(args.token), transport=transport)
    try:
        result = COMMANDS[args.cmd](drive, args)
    except GatewayError as exc:
        print(json.dumps({"ok": False, "error": str(exc), **exc.details}, indent=1))
        return exc.code
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
