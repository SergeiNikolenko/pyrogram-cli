"""Process-level session coordination; releases between bounded operations."""

import asyncio
import fcntl
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import click


@asynccontextmanager
async def session_lock():
    session = os.getenv("TGCLI_SESSION") or os.getenv("SESSION") or "tgcli_session"
    path = Path(session).expanduser().absolute().parent / ".session.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    timeout = float(os.getenv("TGCLI_LOCK_TIMEOUT", "300"))
    if timeout < 0:
        raise click.ClickException("TGCLI_LOCK_TIMEOUT must be nonnegative.")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    started = time.monotonic()
    announced = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not announced:
                    click.echo("tgcli: session busy; waiting for the current operation…", err=True)
                    announced = True
                if time.monotonic() - started >= timeout:
                    raise click.ClickException(f"Session busy for {timeout:g}s. Retry later or set TGCLI_LOCK_TIMEOUT.")
                await asyncio.sleep(0.1)
        yield
    finally:
        os.close(fd)
