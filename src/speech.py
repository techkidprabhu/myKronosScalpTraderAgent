"""
Speech output subagent: says price alerts out loud on this computer, offline.

Settings live in data/speech.json, written by the dashboard (Command Center ->
Price alerts -> Speak on this computer), and are re-read before every line,
so turning speech on or off needs no restart:

  {"enabled": false, "engine": "auto", "rate": 170, "volume": 100,
   "quiet_from": "", "quiet_to": "", "piper_model": ""}

Engines (engine "auto" takes the first one installed):
  piper     natural offline voice: `pip install piper-tts` plus a voice model
            (.onnx) - set piper_model to its path. Played with aplay/paplay.
  espeak    espeak-ng / espeak: `sudo apt install espeak-ng` (robotic but tiny)
  spd-say   speech-dispatcher, preinstalled on many Ubuntu desktops
  say       macOS

Every broker's agent has its own speaker; a file lock (data/speech.lock)
makes them take turns instead of talking over each other. Lines are queued
(at most 20; older ones dropped), and nothing here ever raises into the
trading loop.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "data" / "speech.json"
LOCK_PATH = ROOT / "data" / "speech.lock"
DEFAULTS = {"enabled": False, "engine": "auto", "rate": 170, "volume": 100,
            "quiet_from": "", "quiet_to": "", "piper_model": ""}
ENGINES = ("auto", "piper", "espeak", "spd-say", "say")
SPEAK_TIMEOUT = 45
MAX_QUEUE = 20


def read_settings(path: Path | None = None) -> dict:
    p = Path(path or SETTINGS_PATH)
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError):
        raw = {}
    out = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    out["enabled"] = bool(out["enabled"])
    out["engine"] = out["engine"] if out["engine"] in ENGINES else "auto"
    out["rate"] = int(min(320, max(80, int(out["rate"] or 170))))
    out["volume"] = int(min(100, max(0, int(out["volume"] if out["volume"] is not None else 100))))
    return out


def write_settings(changes: dict, path: Path | None = None) -> dict:
    p = Path(path or SETTINGS_PATH)
    cur = read_settings(p)
    for k, v in (changes or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ("quiet_from", "quiet_to") and v and not _hhmm(v):
            raise ValueError(f"{k} must be HH:MM")
        if k == "engine" and v not in ENGINES:
            raise ValueError(f"engine must be one of {', '.join(ENGINES)}")
        if k == "piper_model" and v and not str(v).strip().endswith(".onnx"):
            raise ValueError("piper_model must be the path of a .onnx voice")
        if k == "piper_model":
            v = str(v or "").strip()
        cur[k] = v
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=1))
    tmp.replace(p)
    return read_settings(p)


def _hhmm(v) -> tuple[int, int] | None:
    try:
        h, m = str(v).split(":")
        h, m = int(h), int(m)
        return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None
    except (ValueError, AttributeError):
        return None


def in_quiet_hours(settings: dict, now: datetime | None = None) -> bool:
    a, b = _hhmm(settings.get("quiet_from")), _hhmm(settings.get("quiet_to"))
    if not a or not b or a == b:
        return False
    now = now or datetime.now()
    t = (now.hour, now.minute)
    return a <= t < b if a < b else (t >= a or t < b)          # overnight window, e.g. 22:00-07:00


MODELS_DIR = ROOT / "models" / "piper"


def piper_exe() -> str | None:
    """The piper command: on PATH, or next to this Python (pip installs it in
    the virtualenv's bin/, which start.sh doesn't put on PATH)."""
    found = shutil.which("piper")
    if found:
        return found
    beside = Path(sys.executable).parent / "piper"
    return str(beside) if beside.exists() else None


def piper_model(settings: dict) -> str:
    """The voice set in the card, else the first .onnx voice in models/piper/."""
    model = str(settings.get("piper_model") or "").strip()
    if model:
        return str(Path(model).expanduser())
    try:
        voices = sorted(MODELS_DIR.glob("*.onnx"))
    except OSError:
        voices = []
    return str(voices[0]) if voices else ""


def _player() -> list[str] | None:
    for cmd in (["paplay"], ["aplay", "-q"], ["afplay"]):
        if shutil.which(cmd[0]):
            return cmd
    return None


def available_engines(settings: dict | None = None) -> dict[str, bool]:
    s = settings or read_settings()
    model = piper_model(s)
    return {
        "piper": bool(piper_exe() and model and Path(model).exists() and Path(model + ".json").exists() and _player()),
        "espeak": bool(shutil.which("espeak-ng") or shutil.which("espeak")),
        "spd-say": bool(shutil.which("spd-say")),
        "say": bool(shutil.which("say")),
    }


def piper_status(settings: dict | None = None) -> dict:
    """What's missing for Piper, for the dashboard."""
    s = settings or read_settings()
    exe, model = piper_exe(), piper_model(s)
    problems = []
    if not exe:
        problems.append("piper command not found (pip install piper-tts in the agent's virtualenv)")
    if not model:
        problems.append("no voice: put a .onnx voice and its .onnx.json in models/piper/ or set its path")
    elif not Path(model).exists():
        problems.append(f"voice file not found: {model}")
    elif not Path(model + ".json").exists():
        problems.append(f"the voice's config is missing: {Path(model).name}.json must sit next to it")
    if not _player():
        problems.append("no audio player (paplay or aplay) found")
    return {"exe": exe, "model": model, "ok": not problems, "problems": problems}


def pick_engine(settings: dict) -> str | None:
    have = available_engines(settings)
    if settings["engine"] != "auto":
        return settings["engine"] if have.get(settings["engine"]) else None
    return next((e for e in ("piper", "espeak", "spd-say", "say") if have[e]), None)


def speak_now(text: str, settings: dict | None = None, *, run=subprocess.run) -> tuple[bool, str]:
    """Say `text` once, blocking, under the shared lock. (ok, engine or reason)."""
    s = settings or read_settings()
    engine = pick_engine(s)
    if engine is None:
        return False, ("no speech engine found - install espeak-ng (sudo apt install espeak-ng) "
                       "or piper-tts with a voice model")
    text = " ".join(str(text).split())[:400]
    rate, vol = s["rate"], s["volume"]
    lock = None
    try:
        if fcntl is not None:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            lock = open(LOCK_PATH, "w")
            fcntl.flock(lock, fcntl.LOCK_EX)
        if engine == "piper":
            with tempfile.TemporaryDirectory() as d:
                wav = os.path.join(d, "say.wav")
                length = round(170 / rate, 2)                     # piper: bigger length_scale = slower
                run([piper_exe(), "--model", piper_model(s), "--output_file", wav, "--length_scale", str(length)],
                    input=text.encode(), capture_output=True, timeout=SPEAK_TIMEOUT, check=True)
                player = _player()
                cmd = player + ([f"--volume={int(65536 * vol / 100)}"] if player[0] == "paplay" else []) + [wav]
                run(cmd, capture_output=True, timeout=SPEAK_TIMEOUT, check=True)
        elif engine == "espeak":
            exe = shutil.which("espeak-ng") or shutil.which("espeak")
            run([exe, "-s", str(rate), "-a", str(int(vol * 2)), text], capture_output=True,
                timeout=SPEAK_TIMEOUT, check=True)
        elif engine == "spd-say":
            run(["spd-say", "--wait", "-r", str(int((rate - 170) / 2)), "-i", str(vol * 2 - 100), text],
                capture_output=True, timeout=SPEAK_TIMEOUT, check=True)
        else:
            run(["say", "-r", str(rate), text], capture_output=True, timeout=SPEAK_TIMEOUT, check=True)
        return True, engine
    except Exception as exc:  # noqa: BLE001
        logger.warning("Speech (%s) failed: %s", engine, exc)
        return False, f"{engine} failed: {exc}"
    finally:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                lock.close()


class Speaker:
    """The speech subagent: a daemon thread that speaks queued lines one at
    a time, checking the dashboard's settings before each."""

    def __init__(self, settings_path: Path | None = None, speak=None):
        self.settings_path = settings_path
        self._speak = speak or speak_now
        self.q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
        self._thread: threading.Thread | None = None
        self._warned = False

    def say(self, text: str) -> bool:
        """Queue a line (dropping the oldest when full). False when speech is off."""
        s = read_settings(self.settings_path)
        if not s["enabled"] or in_quiet_hours(s):
            return False
        while True:
            try:
                self.q.put_nowait(text)
                break
            except queue.Full:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass
        self.start()
        return True

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="speech", daemon=True)
        self._thread.start()

    def _run(self):
        while True:
            text = self.q.get()
            s = read_settings(self.settings_path)
            if not s["enabled"] or in_quiet_hours(s):
                continue
            ok, info = self._speak(text, s)
            if not ok and not self._warned:
                logger.warning("Price alerts can't be spoken: %s", info)
                self._warned = True
            elif ok:
                self._warned = False
