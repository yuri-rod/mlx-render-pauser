#!/usr/bin/env python3
import argparse
import fcntl
import glob
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
DEFAULT_STEP_RE = r"^\s*step (\d+)/(\d+): ([\d.]+)s"
DEFAULT_STAGE_RE = r"^== (\w+) =="
MAX_REQUEST_BYTES = 1024 * 1024
ACTIVE = ("running", "paused", "finishing", "stopping")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def process_table() -> dict[int, dict]:
    res = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat=,command="], capture_output=True, text=True)
    table = {}
    for line in res.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid, ppid, pgid, stat, command = parts
        table[int(pid)] = {"pid": int(pid), "ppid": int(ppid), "pgid": int(pgid), "stat": stat, "command": command}
    return table


def descendants(root: int, table: dict[int, dict]) -> list[dict]:
    if root not in table:
        return []
    children: dict[int, list[int]] = {}
    for proc in table.values():
        children.setdefault(proc["ppid"], []).append(proc["pid"])
    ordered, queue = [], [root]
    while queue:
        pid = queue.pop(0)
        ordered.append(table[pid])
        queue.extend(children.get(pid, []))
    return ordered


def signal_pid(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


class Config:
    def __init__(self, path: Path):
        raw = json.loads(path.read_text())
        base = path.resolve().parent

        def resolve(value: str) -> Path:
            p = Path(os.path.expanduser(value))
            return p if p.is_absolute() else base / p

        self.path = path.resolve()
        self.base = base
        self.queue_command: list[str] = raw["queue_command"]
        self.dry_run_args: list[str] = raw.get("dry_run_args", ["--dry-run"])
        self.resource_profiles = raw.get("resource_profiles", {})
        for name, profile in self.resource_profiles.items():
            if profile["mode"] not in {"exclusive", "guarded"}:
                raise ValueError(f"Invalid resource profile for {name}")
            if profile["mode"] == "exclusive" and not 0 < profile["timeout_seconds"] <= 7200:
                raise ValueError(f"Invalid exclusive workload deadline for {name}")
        self.manifest = resolve(raw["manifest"])
        self.shots_key: str = raw.get("shots_key", "shots")
        self.allowed_job_kinds = raw.get("allowed_job_kinds")
        if self.allowed_job_kinds is not None and (
            not isinstance(self.allowed_job_kinds, list)
            or any(not isinstance(kind, str) or not kind for kind in self.allowed_job_kinds)
        ):
            raise ValueError("allowed_job_kinds must be a list of nonempty strings")
        self.allow_dry_run: bool = raw.get("allow_dry_run", True)
        self.out_dir = resolve(raw["out_dir"])
        self.state_dir = resolve(raw.get("state_dir", "."))
        self.settings: dict[str, dict] = raw.get("settings", {})
        self.outputs: dict[str, str] = raw.get("outputs", {})
        self.done_output: str = raw.get("done_output", "")
        self.done_output_by: dict = raw.get("done_output_by", {})
        self.suspend_wrappers: list[str] = raw.get("suspend_wrappers", [])
        self.reattach_match: list[str] = raw.get("reattach_match", [])
        self.step_re = re.compile(raw.get("progress", {}).get("step_regex", DEFAULT_STEP_RE), re.M)
        self.stage_re = re.compile(raw.get("progress", {}).get("stage_regex", DEFAULT_STAGE_RE), re.M)

    def defaults(self) -> dict:
        values = {key: str(spec.get("default", spec["choices"][0])) for key, spec in self.settings.items()}
        values["dry_run"] = False
        return values

    def choices(self) -> dict:
        return {key: [str(c) for c in spec["choices"]] for key, spec in self.settings.items()}


class Controller:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state_path = cfg.state_dir / "state.json"
        self.log_dir = cfg.state_dir / "logs"
        self.lock = threading.RLock()
        self.worker: threading.Thread | None = None
        self.proc: subprocess.Popen | None = None
        self.state = self._load_state()

    def _load_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            state = {}
        state.setdefault("status", "idle")
        state.setdefault("settings", self.cfg.defaults())
        for key, value in self.cfg.defaults().items():
            state["settings"].setdefault(key, value)
        for key in ("selected", "events", "history", "attempted", "recheck"):
            state.setdefault(key, [])
        state.setdefault("shots", {})
        return state

    def _save(self) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n")
        tmp.replace(self.state_path)

    def _event(self, text: str) -> None:
        self.state["events"] = (self.state["events"] + [f"{now_iso()}  {text}"])[-200:]
        self._save()

    def reattach(self) -> None:
        pid = self.state.get("pid")
        if self.state["status"] != "idle" and pid:
            table = process_table()
            markers = self.cfg.reattach_match or [Path(a).name for a in self.cfg.queue_command[:2]]
            if pid in table and any(m in table[pid]["command"] for m in markers):
                if self.state["status"] == "stopping":
                    self.state["status"] = "running"
                self._event(f"Controller restarted; reattached to {self.state.get('current')} (pid {pid}). The queue continues after it.")
                self.worker = threading.Thread(target=self._run_queue, kwargs={"reattach": True}, daemon=True)
                self.worker.start()
                return
        if self.state["status"] != "idle":
            current = self.state.get("current")
            if current:
                self.state["shots"][current] = {"status": "interrupted", "at": now_iso()}
                self.state["recheck"] = self.state["recheck"] + [current]
            self.state.update(status="idle", pid=None, current=None, paused_at=None)
            self._event("Previous queue was no longer running when the controller started.")

    def manifest_shots(self) -> list[dict]:
        shots = json.loads(self.cfg.manifest.read_text())[self.cfg.shots_key]
        if self.cfg.allowed_job_kinds is not None:
            shots = [shot for shot in shots if shot.get("kind") in self.cfg.allowed_job_kinds]
        return shots

    def output_files(self, kind: str, shot: str, settings: dict) -> list[Path]:
        pattern = self.cfg.outputs.get(kind)
        if not pattern:
            return []
        name = pattern.format(shot=shot, **settings)
        return sorted(Path(p) for p in glob.glob(str(self.cfg.out_dir / name)))

    def done_kind(self, settings: dict) -> str:
        for key, mapping in self.cfg.done_output_by.items():
            if str(settings.get(key)) in mapping:
                return mapping[str(settings.get(key))]
        return self.cfg.done_output

    def is_done(self, shot: str, settings: dict) -> bool:
        record = self.state["shots"].get(shot, {})
        if record.get("resolution") == "superseded" and record.get("completed_by"):
            shot = record["completed_by"]
        kind = self.done_kind(settings)
        return bool(kind) and any(p.stat().st_size > 0 for p in self.output_files(kind, shot, settings))

    def job_result(self, job: dict) -> dict:
        result = dict(job)
        settings = job["settings"]
        native = self.output_files("native", job["shot"], settings)
        result["native"] = str(native[0]) if native else None
        result["output"] = None
        qc_files = self.output_files("qc", job["shot"], settings)
        if qc_files:
            result["output"] = str(qc_files[0])
            try:
                qc = json.loads(qc_files[0].read_text())
                result["output"] = qc.get("output", result["output"])
                probe = qc.get("output_probe") or {}
                video = next((st for st in probe.get("streams", []) if st.get("codec_type") == "video"), None)
                if video:
                    result["video"] = f"{video['width']}x{video['height']} {video.get('codec_name')} {video.get('r_frame_rate')}"
                result["duration"] = (probe.get("format") or {}).get("duration")
                result["decode_ok"] = qc.get("decode_ok")
                result["admission"] = (qc.get("admission") or {}).get("peak_gib")
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return result

    def jobs(self) -> dict:
        settings = self.state["settings"]
        allowed = {shot["shot"] for shot in self.manifest_shots()}
        running = None
        if self.state.get("current"):
            started = self.state.get("shot_started") or time.time()
            running = {"shot": self.state["current"], "status": self.state["status"],
                       "elapsed_s": round((self.state.get("paused_at") or time.time()) - started),
                       "pid": self.state.get("pid"), "log": self.state.get("log")}
        queued = []
        if self.state["status"] != "idle" and not self.state.get("stop_after"):
            attempted = set(self.state["attempted"])
            queued = [s for s in self.state["selected"] if s in allowed and s not in attempted
                      and (settings.get("dry_run") or not self.is_done(s, settings))]
        history = [j for j in self.state["history"]
                   if (self.cfg.allowed_job_kinds is None or j["shot"] in allowed)
                   and (self.cfg.allow_dry_run or not j.get("settings", {}).get("dry_run"))]
        latest = [self.job_result(j) for j in reversed(history[-10:])]
        return {"latest": latest, "running": running, "queued": queued}

    def snapshot(self) -> dict:
        with self.lock:
            settings = self.state["settings"]
            shots = []
            for entry in self.manifest_shots():
                name = entry["shot"]
                record = self.state["shots"].get(name, {})
                status = record.get("status", "pending")
                if status not in ("running", "paused") and self.is_done(name, settings):
                    status = "done"
                shots.append({
                    "shot": name,
                    "beat": entry.get("beat"),
                    "frames": entry.get("frames"),
                    "speaker": entry.get("speaker"),
                    "line": entry.get("line"),
                    "status": status,
                    "note": record.get("note"),
                    "selected": name in self.state["selected"],
                })
            pid = self.state.get("pid")
            tree = descendants(pid, process_table()) if pid else []
            log_tail = ""
            log_path = self.state.get("log")
            if log_path and Path(log_path).is_file():
                with open(log_path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    fh.seek(max(0, fh.tell() - 12000))
                    log_tail = fh.read().decode("utf-8", "replace").replace("\r", "\n")
            progress = None
            if self.state.get("current") and log_tail:
                steps = self.cfg.step_re.findall(log_tail)
                stages = self.cfg.stage_re.findall(log_tail)
                progress = {"stage": stages[-1] if stages else None}
                if steps:
                    done, total = int(steps[-1][0]), int(steps[-1][1])
                    avg = sum(float(x[2]) for x in steps) / len(steps)
                    progress.update(step=done, steps=total, avg_step_s=round(avg, 1), eta_s=round(avg * (total - done)))
            return {
                "status": self.state["status"],
                "progress": progress,
                "current": self.state.get("current"),
                "shot_started": self.state.get("shot_started"),
                "paused_at": self.state.get("paused_at"),
                "settings": settings,
                "choices": self.cfg.choices(),
                "allow_dry_run": self.cfg.allow_dry_run,
                "shots": shots,
                "processes": [{k: p[k] for k in ("pid", "stat", "command")} for p in tree],
                "log": log_path,
                "log_tail": log_tail,
                "events": self.state["events"][-30:],
                "jobs": self.jobs(),
                "queue_command": " ".join(self.cfg.queue_command),
                "manifest": str(self.cfg.manifest),
                "out_dir": str(self.cfg.out_dir),
            }

    def start(self, settings: dict, selected: list[str]) -> None:
        with self.lock:
            if self.state["status"] != "idle":
                raise ValueError(f"Queue is {self.state['status']}; stop it or wait before starting.")
            clean = self.cfg.defaults()
            for key, options in self.cfg.choices().items():
                value = str(settings.get(key, clean[key]))
                if value not in options:
                    raise ValueError(f"Invalid {key}: {value}")
                clean[key] = value
            clean["dry_run"] = bool(settings.get("dry_run"))
            if clean["dry_run"] and not self.cfg.allow_dry_run:
                raise ValueError("Dry runs are disabled for this render queue.")
            wanted = set(selected)
            order = [s["shot"] for s in self.manifest_shots() if s["shot"] in wanted]
            excluded = wanted.difference(order)
            if excluded:
                raise ValueError("Jobs unavailable in this render queue: " + ", ".join(sorted(excluded)))
            if not order:
                raise ValueError("Select at least one shot.")
            if self.cfg.resource_profiles:
                for shot in order:
                    self._command(shot, clean)
            recheck = [s for s in order if self.state["shots"].get(s, {}).get("status") in ("failed", "interrupted", "running", "paused")]
            for shot in order:
                self.state["shots"].pop(shot, None)
            self.state.update(settings=clean, selected=order, recheck=recheck, attempted=[], status="running", stop_after=False)
            self._event(f"Queue started: {len(order)} shot(s), " + " ".join(f"{k}={v}" for k, v in clean.items() if k != "dry_run")
                        + (" DRY RUN" if clean["dry_run"] else ""))
            self.worker = threading.Thread(target=self._run_queue, daemon=True)
            self.worker.start()

    def _command(self, shot: str, settings: dict) -> list[str]:
        values = dict(settings, shot=shot, out_dir=str(self.cfg.out_dir), manifest=str(self.cfg.manifest))
        cmd = [part.format(**values) for part in self.cfg.queue_command]
        if settings.get("dry_run"):
            return cmd + self.cfg.dry_run_args
        if self.cfg.resource_profiles:
            profile = self.cfg.resource_profiles.get(shot, self.cfg.resource_profiles.get("*"))
            if profile is None:
                raise ValueError(f"Missing resource profile for {shot}")
            if profile["mode"] == "exclusive":
                return ["/usr/bin/env", "-u", "GPU_RUN_MEMORY_GIB", "/Users/yuri/.local/bin/gpu-run",
                        "--timeout", str(profile["timeout_seconds"]), "--", *cmd]
            if profile["mode"] == "guarded":
                return ["/usr/bin/env", "-u", "GPU_RUN_MEMORY_GIB", *cmd]
        return cmd

    def _run_queue(self, reattach: bool = False) -> None:
        while True:
            if reattach:
                reattach = False
                shot, settings = self.state["current"], self.state["settings"]
                while self.state.get("pid") in process_table():
                    time.sleep(2)
                with self.lock:
                    code = 0 if settings.get("dry_run") or self.is_done(shot, settings) else None
                    self._finish_shot(shot, code, settings, self.state.get("shot_started") or time.time())
                continue
            with self.lock:
                if self.state.get("stop_after") or self.state["status"] == "stopping":
                    break
                settings = self.state["settings"]
                attempted = set(self.state["attempted"])
                allowed = {shot["shot"] for shot in self.manifest_shots()}
                pending = [s for s in self.state["selected"] if s in allowed and s not in attempted
                           and (settings.get("dry_run") or not self.is_done(s, settings))]
                if not pending:
                    break
                shot = pending[0]
                self.state["attempted"] = self.state["attempted"] + [shot]
                if shot in self.state["recheck"] and not settings.get("dry_run"):
                    self._quarantine_partial(shot, settings)
                self.log_dir.mkdir(parents=True, exist_ok=True)
                log_path = self.log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{shot}.log"
                cmd = self._command(shot, settings)
                with open(log_path, "ab") as log:
                    log.write(f"$ {' '.join(cmd)}\n".encode())
                    log.flush()
                    self.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                                 start_new_session=True, cwd=str(self.cfg.base),
                                                 env=dict(os.environ, PYTHONUNBUFFERED="1"))
                self.state["shots"][shot] = {"status": "running", "at": now_iso()}
                self.state.update(pid=self.proc.pid, current=shot, shot_started=time.time(), log=str(log_path))
                self._event(f"{shot}: started (pid {self.proc.pid})")
            code = self.proc.wait()
            with self.lock:
                self._finish_shot(shot, code, settings, self.state.get("shot_started") or time.time())
        with self.lock:
            stopped = self.state.get("stop_after") or self.state["status"] == "stopping"
            self._event("Queue stopped." if stopped else "Queue finished.")
            self.state.update(status="idle", pid=None, current=None, stop_after=False, paused_at=None)
            self._save()

    def _finish_shot(self, shot: str, code: int | None, settings: dict, started: float) -> None:
        if self.state["status"] == "stopping":
            self.state["shots"][shot] = {"status": "interrupted", "at": now_iso(), "note": "stopped by user"}
            self.state["recheck"] = self.state["recheck"] + [shot]
            self._event(f"{shot}: stopped by user (exit {code})")
        elif code == 0:
            status = "dry-run ok" if settings.get("dry_run") else "done"
            self.state["shots"][shot] = {"status": status, "at": now_iso()}
            self._event(f"{shot}: {status}")
        else:
            note = f"exit {code}, see log" if code is not None else "ended while the controller was restarting; no output found"
            self.state["shots"][shot] = {"status": "failed", "at": now_iso(), "note": note}
            self._event(f"{shot}: failed ({note}). Queue continues with the next shot.")
        self.state["history"] = (self.state["history"] + [{
            "shot": shot,
            "status": self.state["shots"][shot]["status"],
            "exit": code,
            "ended": now_iso(),
            "elapsed_s": round(time.time() - started),
            "settings": dict(settings),
            "log": self.state.get("log"),
        }])[-100:]
        self.state.update(pid=None, current=None, paused_at=None)
        self.proc = None
        self._save()

    def _quarantine_partial(self, shot: str, settings: dict) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

        def move_aside(path: Path) -> None:
            path.rename(path.with_name(f"{path.stem}.interrupted-{stamp}{path.suffix}"))

        frames = next((s.get("frames") for s in self.manifest_shots() if s["shot"] == shot), None)
        for native in self.output_files("native", shot, settings):
            if not self._video_complete(native, frames):
                for sibling in native.parent.glob(native.stem + ".*"):
                    move_aside(sibling)
                self._event(f"{shot}: incomplete {native.name} moved aside as *.interrupted-{stamp}")
        if not self.output_files("qc", shot, settings):
            for final in self.output_files("final", shot, settings):
                move_aside(final)
                self._event(f"{shot}: {final.name} had no QC record; moved aside as *.interrupted-{stamp}")

    @staticmethod
    def _video_complete(path: Path, frames) -> bool:
        if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
            return False
        if frames is not None:
            probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                                    "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                                   capture_output=True, text=True)
            if probe.returncode != 0 or probe.stdout.strip() != str(frames):
                return False
        hwaccel = ["-hwaccel", "videotoolbox"] if os.uname().sysname == "Darwin" else []
        decode = subprocess.run(["ffmpeg", "-v", "error", *hwaccel, "-i", str(path), "-f", "null", "-"],
                                capture_output=True, text=True)
        return decode.returncode == 0 and not decode.stderr.strip()

    def _tree(self) -> list[dict]:
        pid = self.state.get("pid")
        if not pid:
            raise ValueError("No render process is running.")
        tree = descendants(pid, process_table())
        if not tree:
            raise ValueError("The render process has already exited.")
        return tree

    def _is_wrapper(self, proc: dict) -> bool:
        head = proc["command"].split(" -- ", 1)[0]
        return any(marker in head for marker in self.cfg.suspend_wrappers)

    def pause(self) -> None:
        with self.lock:
            if self.state["status"] not in ("running", "finishing"):
                raise ValueError(f"Cannot pause while {self.state['status']}.")
            tree = self._tree()
            by_pid = {p["pid"]: p for p in tree}
            wrappers = {p["pid"] for p in tree if self._is_wrapper(p)}
            delegated = set()
            for wpid in wrappers:
                delegated |= {p["pid"] for p in descendants(wpid, by_pid)}
            for proc in tree:
                if proc["pid"] in wrappers:
                    signal_pid(proc["pid"], signal.SIGTSTP)
                elif proc["pid"] not in delegated:
                    signal_pid(proc["pid"], signal.SIGSTOP)
            deadline = time.time() + 6
            while True:
                table = process_table()
                live = [table[p["pid"]] for p in tree if p["pid"] in table and "caffeinate" not in table[p["pid"]]["command"]]
                if all("T" in p["stat"] for p in live):
                    break
                if time.time() > deadline:
                    for proc in live:
                        if "T" not in proc["stat"]:
                            signal_pid(proc["pid"], signal.SIGSTOP)
                    break
                time.sleep(0.3)
            self.state["prev_status"] = self.state["status"]
            self.state.update(status="paused", paused_at=time.time())
            if self.state.get("current"):
                self.state["shots"][self.state["current"]]["status"] = "paused"
            self._event(f"Paused {self.state.get('current')}. Its GPU memory stays allocated until resume or stop.")

    def resume(self) -> None:
        with self.lock:
            if self.state["status"] != "paused":
                raise ValueError("Queue is not paused.")
            for proc in reversed(self._tree()):
                signal_pid(proc["pid"], signal.SIGCONT)
            if self.state.get("paused_at") and self.state.get("shot_started"):
                self.state["shot_started"] += time.time() - self.state["paused_at"]
            self.state.update(status=self.state.pop("prev_status", "running"), paused_at=None)
            if self.state.get("current"):
                self.state["shots"][self.state["current"]]["status"] = "running"
            self._event("Resumed.")

    def stop_after_current(self) -> None:
        with self.lock:
            if self.state["status"] not in ("running", "paused"):
                raise ValueError(f"Cannot schedule a stop while {self.state['status']}.")
            self.state["stop_after"] = True
            if self.state["status"] == "running":
                self.state["status"] = "finishing"
            else:
                self.state["prev_status"] = "finishing"
            self._event("Will stop after the current shot finishes.")

    def stop_now(self) -> None:
        with self.lock:
            if self.state["status"] not in ("running", "paused", "finishing"):
                raise ValueError(f"Nothing to stop while {self.state['status']}.")
            tree = self._tree()
            self.state["status"] = "stopping"
            self._event("Stopping now: resuming paused processes, then terminating wrappers first so they can clean up.")
        for proc in reversed(tree):
            signal_pid(proc["pid"], signal.SIGCONT)
        time.sleep(0.5)
        wrappers = [p for p in tree if self._is_wrapper(p)]
        for proc in wrappers:
            signal_pid(proc["pid"], signal.SIGTERM)
        deadline = time.time() + 30
        while wrappers and time.time() < deadline and any(p["pid"] in process_table() for p in wrappers):
            time.sleep(0.5)
        root = tree[0]["pid"]
        signal_pid(root, signal.SIGTERM)
        deadline = time.time() + 10
        while time.time() < deadline and descendants(root, process_table()):
            time.sleep(0.5)
        leftovers = descendants(root, process_table())
        for proc in leftovers:
            signal_pid(proc["pid"], signal.SIGKILL)
        if leftovers:
            with self.lock:
                self._event(f"Force-killed {len(leftovers)} leftover process(es).")


def load_token(state_dir: Path) -> str:
    path = state_dir / ".token"
    try:
        token = path.read_text().strip()
        if token:
            return token
    except OSError:
        pass
    state_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(18)
    path.write_text(token + "\n")
    path.chmod(0o600)
    return token


def lan_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    except OSError:
        return None


def make_handler(ctrl: Controller, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _authorized(self) -> bool:
            if self.client_address[0] in ("127.0.0.1", "::1"):
                return True
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            return "rqc" in cookie and secrets.compare_digest(cookie["rqc"].value, token)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path in ("/", "/index.html"):
                given = parse_qs(url.query).get("t", [""])[0]
                if given and secrets.compare_digest(given, token):
                    self.send_response(303)
                    self.send_header("Set-Cookie", f"rqc={token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                if not self._authorized():
                    self._send(403, b"Open the link with ?t=<token> printed by the controller.", "text/plain")
                    return
                self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/status":
                if not self._authorized():
                    self._json(403, {"error": "forbidden"})
                    return
                self._json(200, ctrl.snapshot())
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if (not self._authorized() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}"
                    or self.headers.get("Content-Type") != "application/json"):
                self._json(403, {"error": "forbidden"})
                return
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
                self._json(400, {"error": "Invalid request framing."})
                return
            raw_length = lengths[0] if lengths else "0"
            if not re.fullmatch(r"[0-9]{1,19}", raw_length):
                self._json(400, {"error": "Invalid Content-Length."})
                return
            length = int(raw_length)
            if length > MAX_REQUEST_BYTES:
                self._json(413, {"error": "Request exceeds 1 MiB."})
                return
            try:
                body = json.loads(self.rfile.read(length)) if length else {}
            except (ValueError, RecursionError):
                self._json(400, {"error": "Invalid JSON."})
                return
            if not isinstance(body, dict):
                self._json(400, {"error": "Expected a JSON object."})
                return
            settings, shots = body.get("settings", {}), body.get("shots", [])
            if self.path == "/api/start":
                if not isinstance(settings, dict) or not isinstance(settings.get("dry_run", False), bool):
                    self._json(400, {"error": "Expected settings with an optional boolean dry_run."})
                    return
                if not isinstance(shots, list) or not all(isinstance(shot, str) for shot in shots):
                    self._json(400, {"error": "Expected an array of shot names."})
                    return
            actions = {
                "/api/start": lambda: ctrl.start(settings, shots),
                "/api/pause": ctrl.pause,
                "/api/resume": ctrl.resume,
                "/api/stop-after": ctrl.stop_after_current,
                "/api/stop": ctrl.stop_now,
            }
            action = actions.get(self.path)
            if action is None:
                self._json(404, {"error": "not found"})
                return
            try:
                action()
                self._json(200, ctrl.snapshot())
            except ValueError as exc:
                self._json(409, {"error": str(exc)})

    return Handler


def fmt_secs(seconds: int) -> str:
    return f"{seconds // 60}m{seconds % 60:02d}s"


def print_jobs(jobs: dict, status: str) -> None:
    print(f"Queue: {status}\n")
    print("Latest results:")
    if not jobs["latest"]:
        print("  (none yet)")
    for job in jobs["latest"]:
        print(f"  {job['ended']}  {job['shot']}  {job['status'].upper()} (exit {job['exit']}, {fmt_secs(job['elapsed_s'])})")
        if job.get("video"):
            print(f"      output: {job['output']}  [{job['video']}, {float(job['duration'] or 0):.2f}s, decode_ok={job.get('decode_ok')}]")
        elif job.get("output") or job.get("native"):
            print(f"      output: {job.get('output') or job['native']}")
        print(f"      log:    {job['log']}")
    print("\nRunning:")
    run = jobs["running"]
    if run:
        print(f"  {run['shot']}  {run['status']}  {fmt_secs(run['elapsed_s'])}  pid {run['pid']}\n      log: {run['log']}")
    else:
        print("  (nothing)")
    print("\nQueued:")
    for i, shot in enumerate(jobs["queued"], 1):
        print(f"  {i:2d}. {shot}")
    if not jobs["queued"]:
        print("  (empty)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Browser control for a local render queue: pause, resume, stop and restart long GPU jobs")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--lan", action="store_true", help="also listen on the local network (phone access, token required)")
    parser.add_argument("--open", action="store_true", help="open the page in the default browser")
    parser.add_argument("--print", dest="print_jobs", action="store_true", help="print latest, running and queued jobs, then exit")
    args = parser.parse_args()

    cfg = Config(args.config)

    if args.print_jobs:
        try:
            import urllib.request
            with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/api/status", timeout=3) as res:
                snap = json.loads(res.read())
            print_jobs(snap["jobs"], snap["status"])
        except OSError:
            ctrl = Controller(cfg)
            print_jobs(ctrl.jobs(), ctrl.state["status"] + " (controller not running)")
        return

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    instance = open(cfg.state_dir / ".controller.lock", "w")
    try:
        fcntl.flock(instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"Another controller is already using {cfg.state_dir}. Use that one, or stop it first.")

    ctrl = Controller(cfg)
    token = load_token(cfg.state_dir)
    try:
        server = ThreadingHTTPServer(("0.0.0.0" if args.lan else "127.0.0.1", args.port), make_handler(ctrl, token))
    except OSError as exc:
        raise SystemExit(f"Cannot listen on port {args.port}: {exc.strerror}. Pick another with --port.")
    ctrl.reattach()
    url = f"http://127.0.0.1:{args.port}/"
    print(f"MLX RenderPauser: {url}", flush=True)
    if args.lan:
        print(f"Phone (same network): http://{lan_address() or '<this-machine-ip>'}:{args.port}/?t={token}", flush=True)
    if args.open:
        opener = "open" if os.uname().sysname == "Darwin" else "xdg-open"
        if shutil.which(opener):
            subprocess.run([opener, url])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if ctrl.state.get("pid"):
            print(f"\nController closed. pid {ctrl.state['pid']} keeps running; start the controller again to reattach.")


if __name__ == "__main__":
    main()
