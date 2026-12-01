"""droso-pipe worker: asks the NAS for work, runs the tool, hands the results back.

    python droso_worker.py --config worker.toml           # keep running
    python droso_worker.py --config worker.toml --once    # one run at most, then exit

Pure standard library (Python 3.11+); psutil is optional and only used to detect recording software.
Same program on Windows (Rig 1 PC) and Linux (milky). The config says how this machine reaches the
store: a mounted path/UNC share ("path"), or rclone ("rclone").
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import urllib.error
import urllib.request
from pathlib import Path

CHUNK = 8 * 1024 * 1024


def log(msg: str):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# --- server ------------------------------------------------------------------------------------

class Api:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token

    def post(self, path: str, body: dict | None = None):
        req = urllib.request.Request(f"{self.url}/api/{path}", data=json.dumps(body or {}).encode(),
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            return None if r.status == 204 else json.loads(r.read() or b"{}")


# --- storage -----------------------------------------------------------------------------------

class Storage:
    """How this machine reaches the store: a path (Z:\\, \\\\lab-nas\\videos, /mnt/nas/videos) or rclone."""

    def __init__(self, cfg: dict):
        self.mode = cfg.get("mode", "path")
        self.root = Path(cfg["root"]) if self.mode == "path" else None
        self.remote = cfg.get("remote", "").rstrip("/")
        self.rclone = cfg.get("rclone", "rclone")
        # Folder with raw videos moved off the NAS (same relative paths), on the machine that holds them.
        self.archive = Path(cfg["archive"]) if cfg.get("archive") else None

    def problem(self) -> str:
        """Why the store cannot be read right now, or "". After a restart Windows may not be logged in to the
        share yet; every run would then fail at once, so the worker waits instead of taking work."""
        if self.mode != "path":
            return ""
        try:
            next(os.scandir(self.root), None)
            return ""
        except OSError as e:
            return f"cannot open {self.root}: {e.strerror or e}"

    def input_path(self, rel: str, scratch: Path, archived: bool = False) -> Path:
        if archived:                                     # no longer on the NAS
            if self.archive is None or not (self.archive / rel).is_file():
                raise RuntimeError(f"{rel} is in the archive, which this machine does not have")
            return self.archive / rel
        if self.mode == "path":
            return self.root / rel                       # read directly from the share
        local = scratch / Path(rel).name
        subprocess.run([self.rclone, "copyto", f"{self.remote}/{rel}", str(local)], check=True)
        return local

    def upload(self, folder: Path, staging_rel: str):
        if self.mode == "path":
            dest = self.root / staging_rel
            dest.mkdir(parents=True, exist_ok=True)
            for f in folder.iterdir():
                if f.is_file():
                    shutil.copyfile(f, dest / f.name)
        else:
            subprocess.run([self.rclone, "copy", str(folder), f"{self.remote}/{staging_rel}"], check=True)


# --- guards ------------------------------------------------------------------------------------

def running_processes() -> set[str]:
    try:
        import psutil
        return {(p.info["name"] or "").lower() for p in psutil.process_iter(["name"])}
    except ImportError:
        cmd = ["tasklist", "/FO", "CSV", "/NH"] if os.name == "nt" else ["ps", "-eo", "comm="]
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        return {line.split(",")[0].strip('"').lower() for line in out.splitlines() if line}


def may_work(cfg: dict) -> tuple[bool, str]:
    """Recording always wins: no work while recording software runs, or outside the allowed hours."""
    busy = {p.lower() for p in cfg.get("pause_while_running", [])} & running_processes()
    if busy:
        return False, f"recording software running ({', '.join(sorted(busy))})"
    hours = cfg.get("active_hours")                     # e.g. "18:00-07:00"
    if hours:
        start, end = (dt.time.fromisoformat(h) for h in hours.split("-"))
        now = dt.datetime.now().time()
        inside = start <= now < end if start < end else (now >= start or now < end)
        if not inside:
            return False, f"outside active hours {hours}"
    return True, ""


# --- one run -----------------------------------------------------------------------------------

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def heartbeat(api: Api, run_id: int, stop: threading.Event, cancelled: threading.Event, every: int = 60):
    """Until the run ends. Keeps beating after a cancel too: the server then still sees this machine as online."""
    while not stop.wait(every):
        try:
            if api.post(f"runs/{run_id}/heartbeat").get("cancel") and not cancelled.is_set():
                log(f"run {run_id}: cancelled by the server, stopping the tool")
                cancelled.set()
        except Exception as e:  # noqa: BLE001 - a missed heartbeat is not fatal
            log(f"heartbeat failed: {e}")


def start_tool(cmd: list) -> subprocess.Popen:
    """In its own process group, so a cancel can stop everything it started (MATLAB and its pool workers)."""
    extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", **extra)


def kill_tree(proc: subprocess.Popen) -> None:
    """The tool and every process it started: those keep the output pipe open, so killing only the tool
    would leave the worker waiting for MATLAB to finish on its own."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.kill()


def stop_when_cancelled(proc: subprocess.Popen, cancelled: threading.Event, done: threading.Event):
    while not done.is_set():
        if cancelled.wait(5):
            kill_tree(proc)
            return


def execute(cfg: dict, api: Api, storage: Storage, spec: dict) -> None:
    run_id, tool_key = spec["run"], f"{spec['tool']}@{spec['version']}"
    work = Path(cfg["scratch"]) / f"run-{run_id}"
    shutil.rmtree(work, ignore_errors=True)
    (work / "in").mkdir(parents=True)
    out = work / "out"
    out.mkdir()
    stop, cancelled = threading.Event(), threading.Event()
    beat = threading.Thread(target=heartbeat, args=(api, run_id, stop, cancelled), daemon=True)
    beat.start()
    output_lines: list[str] = []
    try:
        inputs = [{**i, "path": str(storage.input_path(i["rel_path"], work / "in", i.get("archived", False)))}
                  for i in spec["inputs"]]
        (work / "inputs.json").write_text(json.dumps(inputs, indent=2))
        (work / "params.json").write_text(json.dumps(spec["params"], indent=2))
        cmd = [*cfg["tools"][tool_key]["command"],
               "--inputs", str(work / "inputs.json"), "--params", str(work / "params.json"), "--out", str(out)]
        log(f"run {run_id}: {tool_key} for {spec.get('recording')}")
        proc = start_tool(cmd)
        tool_done = threading.Event()
        threading.Thread(target=stop_when_cancelled, args=(proc, cancelled, tool_done), daemon=True).start()
        try:
            for line in proc.stdout:            # a tool may print nothing for a long time: cancel does not wait
                output_lines.append(line.rstrip())
        finally:
            tool_done.set()
        if proc.wait() != 0:
            raise RuntimeError("cancelled by the server" if cancelled.is_set() else f"tool exited with {proc.returncode}")

        outputs = json.loads((out / "outputs.json").read_text())["outputs"]
        files = [{"path": f.name, "sha256": sha256_of(f), "size_bytes": f.stat().st_size}
                 for f in sorted(out.iterdir()) if f.is_file() and f.name != "outputs.json"]
        storage.upload(out, spec["staging"])
        api.post(f"runs/{run_id}/complete", {"files": files, "outputs": outputs, "log": "\n".join(output_lines[-300:])})
        log(f"run {run_id}: done, {len(files)} file(s) handed over")
    except Exception as e:  # noqa: BLE001 - report every failure to the server
        detail = "".join(traceback.format_exception_only(e)).strip()
        log(f"run {run_id}: failed: {detail}")
        try:
            api.post(f"runs/{run_id}/fail", {"error": detail, "log": "\n".join(output_lines[-300:])})
        except Exception as e2:  # noqa: BLE001
            log(f"could not report the failure: {e2}")
    finally:
        stop.set()
        if not cfg.get("keep_scratch"):
            shutil.rmtree(work, ignore_errors=True)


# --- main loop ---------------------------------------------------------------------------------

def work_once(cfg: dict, api: Api, storage: Storage) -> bool:
    ok, why = may_work(cfg)
    if ok and (why := storage.problem()):
        ok = False
    if not ok:
        log(f"waiting: {why}")
        try:
            api.post("worker/status", {"state": "paused", "detail": why})     # shown on the Machines page
        except (urllib.error.URLError, OSError):
            pass                                         # an older server, or not reachable: not important
        return False
    spec = api.post("runs/claim", {"tools": list(cfg["tools"]), "archive": storage.archive is not None})
    if not spec:
        return False
    execute(cfg, api, storage, spec)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    cfg = tomllib.loads(Path(args.config).read_text())
    if os.name != "nt":
        os.umask(0o002)                                  # staging files stay writable for the NAS group
    api, storage = Api(cfg["server"], cfg["token"]), Storage(cfg["storage"])
    log(f"worker {cfg.get('name', '?')} offering {', '.join(cfg['tools'])}")
    while True:
        try:
            did = work_once(cfg, api, storage)
        except (urllib.error.URLError, OSError) as e:
            log(f"server not reachable: {e}")
            did = False
        if args.once:
            return
        if not did:
            time.sleep(cfg.get("poll_seconds", 30))


if __name__ == "__main__":
    sys.exit(main())
