"""One-click system update (batch 8, item 6).

Does what the admin used to type in a terminal: back up the database, pull
the current branch, rebuild the frontend, then tell the admin to restart.

Safety rules:
  * refuses when the checkout has uncommitted changes to tracked files;
  * backs up the database file BEFORE pulling (migrations run at startup);
  * ``git pull --ff-only`` so a diverged branch fails loudly, never merges;
  * every step records its result, a failure stops the run and is shown;
  * runs in a background thread so the UI is not frozen for minutes.
"""
from __future__ import annotations

import logging
import shutil
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from broast_pos.operations.auto_backup import run_backup

logger = logging.getLogger(__name__)

_TAIL_LINES = 12


def _tail(text: str) -> str:
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return "\n".join(lines[-_TAIL_LINES:])


class SystemUpdater:
    def __init__(
        self,
        repo_root: str | Path,
        db_path: str | Path,
        *,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
        backup_fn: Callable[..., Path | None] = run_backup,
        mirror_dir: str | Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._root = Path(repo_root)
        self._db_path = db_path
        self._run = runner or subprocess.run
        self._backup = backup_fn
        self._mirror_dir = mirror_dir
        self._which = which
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state: dict = {"state": "idle", "steps": [], "needs_restart": False, "error": None}

    # -- public -----------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            return {
                "state": self._state["state"],
                "steps": [dict(s) for s in self._state["steps"]],
                "needs_restart": self._state["needs_restart"],
                "error": self._state["error"],
            }

    def start(self, *, background: bool = True) -> dict:
        """Begin an update. Returns the status; raises ValueError if one is running."""
        with self._lock:
            if self._state["state"] == "running":
                raise ValueError("التحديث شغال بالفعل")
            self._state = {"state": "running", "steps": [], "needs_restart": False, "error": None}
        if background:
            self._thread = threading.Thread(target=self._work, name="system-update", daemon=True)
            self._thread.start()
        else:
            self._work()
        return self.status()

    def relaunch(self, *, popen: Callable[..., object] = subprocess.Popen,
                 delay_seconds: int = 3) -> None:
        """Start a fresh copy of the app (same Python, same venv, same folder).

        Only allowed after a successful update. The new process waits a few
        seconds (``sleep``) so the old one can release the database and the
        window, then starts. The caller must quit the current app afterwards.
        Raises ValueError when no finished update is waiting for a restart.
        """
        with self._lock:
            if not self._state["needs_restart"]:
                raise ValueError("مفيش تحديث خلص ومستني إعادة تشغيل")
        args = [sys.executable, "-m", "broast_pos.main"]
        if os.name == "nt":
            popen(args, cwd=str(self._root), creationflags=0x00000008 | 0x00000200)
        else:
            popen(["sh", "-c", f"sleep {int(delay_seconds)}; exec \"$@\"", "sh", *args],
                  cwd=str(self._root), start_new_session=True,
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # -- internals --------------------------------------------------------
    def _step(self, name: str, status: str, detail: str = "") -> None:
        with self._lock:
            steps = self._state["steps"]
            for s in steps:
                if s["name"] == name:
                    s.update(status=status, detail=detail)
                    return
            steps.append({"name": name, "status": status, "detail": detail})

    def _fail(self, name: str, detail: str) -> None:
        self._step(name, "error", detail)
        with self._lock:
            self._state["state"] = "error"
            self._state["error"] = f"{name}: {detail}" if detail else name

    def _cmd(self, args: list[str], cwd: Path, timeout: int) -> tuple[bool, str]:
        try:
            r = self._run(args, cwd=str(cwd), capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return False, f"الأمر غير موجود: {args[0]}"
        except subprocess.TimeoutExpired:
            return False, "انتهت المهلة قبل ما الأمر يخلص"
        except Exception as exc:  # never let the thread die silently
            return False, str(exc)
        out = _tail((r.stdout or "") + "\n" + (r.stderr or ""))
        return r.returncode == 0, out

    def _work(self) -> None:
        try:
            self._work_inner()
        except Exception as exc:
            logger.exception("system update crashed")
            self._fail("خطأ غير متوقع", str(exc))

    def _work_inner(self) -> None:
        git = self._which("git")
        if not git or not (self._root / ".git").exists():
            return self._fail("فحص Git", "git غير متاح أو المجلد مش نسخة git")
        # 1) uncommitted changes
        self._step("فحص التعديلات المحلية", "running")
        ok, out = self._cmd([git, "status", "--porcelain", "--untracked-files=no"], self._root, 60)
        if not ok:
            return self._fail("فحص التعديلات المحلية", out)
        if out.strip():
            return self._fail("فحص التعديلات المحلية",
                              "في تعديلات محلية على الملفات. اتراجع عنها أو احفظها الأول:\n" + out)
        self._step("فحص التعديلات المحلية", "ok")
        ok, branch = self._cmd([git, "rev-parse", "--abbrev-ref", "HEAD"], self._root, 30)
        branch = branch.strip().splitlines()[-1] if branch.strip() else ""
        if not ok or not branch or branch == "HEAD":
            return self._fail("فحص الفرع", "مش على فرع محدد (detached HEAD)")
        # 2) database backup first
        self._step("نسخة احتياطية للداتا بيز", "running")
        db = Path(str(self._db_path))
        if str(self._db_path) not in ("", ":memory:") and db.is_file():
            res = self._backup(self._db_path, reason="preupdate", mirror_dir=self._mirror_dir)
            if res is None:
                return self._fail("نسخة احتياطية للداتا بيز", "فشل النسخ. التحديث اتلغى ومفيش حاجة اتغيرت")
            self._step("نسخة احتياطية للداتا بيز", "ok", str(res))
        else:
            self._step("نسخة احتياطية للداتا بيز", "ok", "مفيش ملف داتا بيز لنسخه")
        # 3) pull
        self._step("سحب التحديثات", "running", branch)
        ok, out = self._cmd([git, "pull", "--ff-only", "origin", branch], self._root, 180)
        if not ok:
            return self._fail("سحب التحديثات", out or "فشل git pull")
        self._step("سحب التحديثات", "ok", out)
        # 4) frontend
        front = self._root / "frontend"
        if (front / "package.json").is_file():
            npm = self._which("npm")
            if not npm:
                return self._fail("بناء الواجهة", "npm غير متاح. الكود اتسحب بس الواجهة لسه ما اتبنتش")
            self._step("تثبيت حزم الواجهة", "running")
            ok, out = self._cmd([npm, "install"], front, 900)
            if not ok:
                return self._fail("تثبيت حزم الواجهة", out)
            self._step("تثبيت حزم الواجهة", "ok")
            self._step("بناء الواجهة", "running")
            ok, out = self._cmd([npm, "run", "build"], front, 900)
            if not ok:
                return self._fail("بناء الواجهة", out)
            self._step("بناء الواجهة", "ok")
        with self._lock:
            self._state["state"] = "done"
            self._state["needs_restart"] = True
