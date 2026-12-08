"""A chatty process that handles SIGTERM exits on it at teardown, and what it
wrote last reaches its tee.

Cleanup runs with the event loop blocked or stopped, so the pump that drains a
spawned process's stdout no longer runs: the 64 KiB pipe fills, and a writer
whose SIGTERM handler only sets a flag (so its write restarts) stays blocked in
write() and is SIGKILLed 3 s later.
"""
import asyncio, io, sys
import structlog
from adapters.process import SpawnProcessOracle
from engine.oracle import StreamContext

# writes until SIGTERM sets the flag, then says so and exits 0; os.write retries
# on EINTR after the handler returns, so a full pipe keeps it inside the write
CHATTY = r"""
import os, signal
stop = []
signal.signal(signal.SIGTERM, lambda *a: stop.append(1))
os.write(1, b"ready\n")
line = b"x" * 4095 + b"\n"
while not stop:
    os.write(1, line)
os.write(1, b"bye after SIGTERM\n")
"""


def _capture():
    cap = []
    structlog.configure(processors=[lambda l, m, e: cap.append(dict(e)) or e,
                                    structlog.processors.JSONRenderer()],
                        logger_factory=structlog.PrintLoggerFactory(io.StringIO()))
    return cap


def test_chatty_process_exits_on_sigterm_and_its_last_line_is_teed(tmp_path):
    cap = _capture()

    async def main():
        ctx = StreamContext()
        ctx.metadata["result_dir"] = str(tmp_path)
        v, ctx = await SpawnProcessOracle([sys.executable, "-c", CHATTY], "chatty", "ready")(ctx, 10)
        await asyncio.sleep(0.3)
        # cleanup is synchronous and blocks the loop, as the runner's teardown does
        ctx.cleanup()
    asyncio.run(main())

    events = [e.get("event") for e in cap if e.get("name") == "chatty"]
    term = next(e for e in cap if e.get("event") == "process.sigterm")
    assert "process.sigkill" not in events, (events, term)
    assert "process.exited_cleanly" in events, events
    raw = (tmp_path / "streams" / "chatty.raw").read_bytes()
    assert raw.endswith(b"bye after SIGTERM\n"), raw[-80:]


def test_sigterm_records_what_the_process_was_blocked_in(tmp_path):
    cap = _capture()

    async def main():
        ctx = StreamContext()
        ctx.metadata["result_dir"] = str(tmp_path)
        await SpawnProcessOracle(["sleep", "30"], "sleeper", None)(ctx, 5)
        await asyncio.sleep(0.2)
        ctx.cleanup()
    asyncio.run(main())

    term = next(e for e in cap if e.get("event") == "process.sigterm")
    # the kernel's wait channel and state, read just before the signal
    assert term.get("state") == "S" and term.get("wchan"), term
