"""Turns an uploaded .docx or .pdf into text without trusting the file. The reading itself happens in
extract_worker.py, in a separate process with hard limits."""
import logging
import os
import subprocess
import sys
import threading

from fastapi import HTTPException

from app.services.extract_worker import EXIT_UNREADABLE

logger = logging.getLogger(__name__)

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extract_worker.py")
TIMEOUT_SECONDS = 40
WAIT_FOR_TURN_SECONDS = 30

# One document at a time per API worker, so several uploads together cannot add up to the container's memory
_turn = threading.BoundedSemaphore(1)


def _environment() -> dict:
    # Nothing of ours: the reader needs no settings and must not be able to leak any
    return {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TMP", "TEMP") if k in os.environ}


def extract(kind: str, data: bytes) -> str:
    """`kind` is "docx" or "pdf". Raises HTTPException with something the customer can act on."""
    if not _turn.acquire(timeout=WAIT_FOR_TURN_SECONDS):
        raise HTTPException(status_code=503, detail="Other files are being read right now. Try again in a minute.", headers={"Retry-After": "60"})
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", WORKER, kind],     # -I: ignore the environment and the current folder
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT_SECONDS, env=_environment(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("%s refused: reading it took longer than %ss", kind, TIMEOUT_SECONDS)
        raise _too_large()
    finally:
        _turn.release()

    if result.returncode == 0:
        return result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode == EXIT_UNREADABLE:
        raise HTTPException(status_code=400, detail=f"Could not parse that {kind.upper()}.")
    # EXIT_TOO_LARGE, or the process was stopped by one of its limits
    logger.warning("%s refused: too large to read (exit %s)", kind, result.returncode)
    raise _too_large()


def _too_large() -> HTTPException:
    return HTTPException(status_code=400, detail="That file is too large or too complex to read. Split it into smaller files.")
