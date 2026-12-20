"""Behaviour tests for optional-skills/creative/comfyui-colab-drive/scripts/colab_drive.py.

No network: Drive is replaced by an in-memory fake (command logic) or by a fake
transport (request shape, token refresh). Stdlib + pytest only.
"""

from __future__ import annotations

import importlib.util
import json
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "optional-skills" / "creative" / "comfyui-colab-drive" / "scripts" / "colab_drive.py"


def _load():
    spec = importlib.util.spec_from_file_location("colab_drive", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cd = _load()

WORKFLOW = {
    "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 20, "model": ["4", 0]}},
    "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "x.safetensors"}},
    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "old", "clip": ["4", 1]}},
}


class FakeDrive:
    """Folder tree keyed by id; implements the slice of Drive the commands use."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.n = 0
        self.jobs = self.mkdir("AI-jobs", "root")
        self.outputs = self.mkdir("AI-outputs", "root")
        self.done = self.mkdir("_done", self.jobs)
        self.failed = self.mkdir("_failed", self.jobs)

    def mkdir(self, name, parent):
        return self.add(name, parent, folder=True)

    def add(self, name, parent, data=b"", folder=False, modified=None):
        self.n += 1
        fid = f"id{self.n}"
        self.files[fid] = {"id": fid, "name": name, "parent": parent, "folder": folder,
                           "size": str(len(data)), "modifiedTime": modified
                           or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        self.blobs[fid] = data
        return fid

    def move(self, name, src, dst):
        for f in self.files.values():
            if f["name"] == name and f["parent"] == src:
                f["parent"] = dst

    # Drive interface -------------------------------------------------------
    def folder(self, name, parent="root"):
        for f in self.files.values():
            if f["folder"] and f["name"] == name and f["parent"] == parent:
                return f["id"]
        raise cd.GatewayError(f"Drive folder '{name}' not found")

    def find(self, name, parent):
        return next((dict(f) for f in self.files.values()
                     if f["name"] == name and f["parent"] == parent), None)

    def list(self, query, **_kw):
        parent = query.split("' in parents")[0].rsplit("'", 1)[-1]
        out = [dict(f) for f in self.files.values() if f["parent"] == parent and not f["folder"]]
        if "name = '" in query:
            want = query.split("name = '")[1].split("'")[0]
            out = [f for f in out if f["name"] == want]
        if "name contains '" in query:
            want = query.split("name contains '")[1].split("'")[0]
            out = [f for f in out if want in f["name"]]
        return out

    def request(self, path, **_kw):
        return {"user": {"emailAddress": "me@example.com"}}

    def upload_json(self, name, parent, payload):
        return {"id": self.add(name, parent, payload), "name": name}

    def download(self, fid):
        return self.blobs[fid]


def _wf_file(tmp_path, wf=WORKFLOW, name="portrait_api.json"):
    p = tmp_path / name
    p.write_text(json.dumps(wf), encoding="utf-8")
    return p


def _args(**kw):
    base = dict(workflow="", set=None, prefix="", job="", out="", timeout=60, poll=1)
    base.update(kw)
    return SimpleNamespace(**base)


# -- workflow validation ------------------------------------------------------

def test_editor_format_is_rejected(tmp_path):
    p = _wf_file(tmp_path, {"nodes": [], "links": []})
    with pytest.raises(cd.GatewayError, match="editor format"):
        cd.load_workflow(p)


def test_bom_prefixed_workflow_loads(tmp_path):
    p = tmp_path / "bom.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(WORKFLOW).encode())
    assert cd.load_workflow(p)["3"]["class_type"] == "KSampler"


def test_overrides_parse_json_and_reject_links():
    wf = json.loads(json.dumps(WORKFLOW))
    applied = cd.apply_overrides(wf, ["3.steps=30", "6.text=a fox, snow", "3.seed=random"])
    assert wf["3"]["inputs"]["steps"] == 30
    assert wf["6"]["inputs"]["text"] == "a fox, snow"
    assert isinstance(wf["3"]["inputs"]["seed"], int) and wf["3"]["inputs"]["seed"] != 1
    assert [a["input"] for a in applied] == ["steps", "text", "seed"]
    with pytest.raises(cd.GatewayError, match="link"):
        cd.apply_overrides(wf, ["3.model=foo"])
    with pytest.raises(cd.GatewayError, match="no input"):
        cd.apply_overrides(wf, ["3.stepz=4"])
    with pytest.raises(cd.GatewayError, match="not in the workflow"):
        cd.apply_overrides(wf, ["99.text=x"])


# -- submit / wait --------------------------------------------------------------

def test_submit_uploads_overridden_job_with_unique_name(tmp_path):
    drive = FakeDrive()
    res = cd.cmd_submit(drive, _args(workflow=str(_wf_file(tmp_path)), set=["6.text=new"]))
    assert res["job"].startswith("portrait_api-")
    up = drive.find(res["job"] + ".json", drive.jobs)
    assert up is not None
    assert json.loads(drive.blobs[up["id"]])["6"]["inputs"]["text"] == "new"
    again = cd.cmd_submit(drive, _args(workflow=str(_wf_file(tmp_path))))
    assert again["job"] != res["job"]


def test_wait_downloads_only_this_jobs_outputs(tmp_path):
    drive = FakeDrive()
    job = "fox-1"
    drive.add(f"{job}.json", drive.jobs, b"{}")
    drive.add(f"{job}_ComfyUI_00001_.png", drive.outputs, b"PNG1")
    drive.add(f"{job}-2_ComfyUI_00001_.png", drive.outputs, b"OTHER")  # different job, same stem start
    ticks = iter(range(100))

    def sleep(_s):
        drive.move(f"{job}.json", drive.jobs, drive.done)

    out = tmp_path / "out"
    res = cd.cmd_wait(drive, _args(job=job, out=str(out)), sleep=sleep, clock=lambda: next(ticks))
    assert res["state"] == "done"
    assert [o["name"] for o in res["outputs"]] == [f"{job}_ComfyUI_00001_.png"]
    assert (out / f"{job}_ComfyUI_00001_.png").read_bytes() == b"PNG1"


def test_wait_reports_failed_job_with_exit_code_2():
    drive = FakeDrive()
    drive.add("bad-1.json", drive.failed, b"{}")
    with pytest.raises(cd.GatewayError) as exc:
        cd.cmd_wait(drive, _args(job="bad-1"), sleep=lambda s: None, clock=lambda: 0)
    assert exc.value.code == 2


def test_wait_times_out_with_stale_worker_hint():
    drive = FakeDrive()
    drive.add("slow-1.json", drive.jobs, b"{}")
    old = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    drive.add(cd.HEARTBEAT, "root", b"x", modified=old)
    ticks = iter([0, 0, 100, 100])
    with pytest.raises(cd.GatewayError) as exc:
        cd.cmd_wait(drive, _args(job="slow-1", timeout=50), sleep=lambda s: None,
                    clock=lambda: next(ticks))
    assert exc.value.code == 3
    assert exc.value.details["worker"] == "stale"
    assert exc.value.details["state"] == "pending"


def test_job_names_cannot_inject_into_drive_queries():
    with pytest.raises(cd.GatewayError):
        cd._check_job("x' or name contains '")
    assert cd._safe_name("../../etc/passwd") == "passwd"


# -- transport level ----------------------------------------------------------------

def test_cli_refreshes_token_and_resolves_folders_under_my_drive(tmp_path, capsys):
    token = tmp_path / "tok.json"
    token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))
    seen = []

    def transport(req, _timeout):
        seen.append(req)
        if req.full_url.startswith("https://oauth2.googleapis.com/token"):
            assert b"refresh_token=r" in req.data
            return json.dumps({"access_token": "AT"}).encode()
        assert req.get_header("Authorization") == "Bearer AT"
        if "/about" in req.full_url:
            return json.dumps({"user": {"emailAddress": "me@example.com"}}).encode()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query).get("q", [""])[0]
        if "mimeType = 'application/vnd.google-apps.folder'" in q:
            assert "'root' in parents" in q
            return json.dumps({"files": [{"id": "JOBS", "name": "AI-jobs"}]}).encode()
        if "'JOBS' in parents" in q:
            return json.dumps({"files": [{"name": "a.json"}, {"name": "notes.txt"}]}).encode()
        return json.dumps({"files": []}).encode()

    rc = cd.main(["--token", str(token), "status"], transport=transport)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["drive_account"] == "me@example.com"
    assert out["pending_jobs"] == ["a.json"]
    assert out["worker"] == "unknown"
    assert sum("oauth2" in r.full_url for r in seen) == 1  # token refreshed once per run


def test_cli_missing_token_file_exits_1(tmp_path, capsys):
    rc = cd.main(["--token", str(tmp_path / "nope.json"), "status"], transport=lambda r, t: b"")
    assert rc == 1
    assert "not found" in json.loads(capsys.readouterr().out)["error"]
