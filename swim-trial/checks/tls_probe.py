"""Connect the recorder to a TLS server on this computer and say whether it was trusted.

Usage: python tls_probe.py TRUST_DIRECTORY PORT pass|refuse

The server is ``openssl s_server``, which completes the TLS handshake and then
never answers Solace's login. So a trusted certificate ends in a connection
timeout after about 30 seconds, and an untrusted one is refused at once. The
made-up password must appear in neither the error nor anything Solace's
client logs. ``tls_check.sh`` sets the server up and runs this.
"""

from __future__ import annotations

import io
import logging
import sys
from pathlib import Path

from droneradar import tais

_PASSWORD = "probe-password-not-real"


def attempt(trust: Path, port: str) -> tuple[str, bool]:
    """Try to connect and classify what happened.

    Args:
        trust: Directory of trusted root certificates.
        port: Port of the local TLS server.

    Returns:
        ``pass`` if the certificate was trusted, ``refuse`` if it was not,
        else the error itself; and whether the password showed up anywhere.
    """
    logged = io.StringIO()
    logging.basicConfig(level=logging.DEBUG, stream=logged, force=True)
    settings = tais.Settings(
        host=f"tcps://localhost:{port}",
        vpn="LOCALTEST",
        username="probe-user",
        queue="probe.queue",
        trust=trust,
        password=_PASSWORD,
    )
    try:
        service, receiver = tais.connect(settings, lambda *_: None)
    except Exception as exc:  # noqa: BLE001  the Solace client's errors, whatever they are
        error = f"{type(exc).__name__}: {exc}"
    else:
        receiver.terminate()
        service.disconnect()
        error = "connected, which a server that cannot speak Solace's protocol should not allow"
    leaked = _PASSWORD in error or _PASSWORD in logged.getvalue()
    if "UNTRUSTED_CERTIFICATE" in error:
        return "refuse", leaked
    if "SOLCLIENT_SUBCODE_TIMEOUT" in error:
        return "pass", leaked
    return error, leaked


def main(argv: list[str]) -> int:
    """Run one attempt and compare it with what was expected.

    Args:
        argv: Trust directory, port, and ``pass`` or ``refuse``.

    Returns:
        Process exit code: 0 if the outcome is the expected one and the
        password stayed out of the error and the log.
    """
    if len(argv) != 3 or argv[2] not in ("pass", "refuse"):
        print(__doc__)
        return 2
    outcome, leaked = attempt(Path(argv[0]), argv[1])
    good = outcome == argv[2] and not leaked
    words = {"pass": "trusted", "refuse": "refused"}
    print(
        f"{'ok' if good else 'FAILED'}: with the '{argv[0]}' certificates the server was "
        f"{words.get(outcome, outcome)} (expected: {words[argv[2]]}); "
        f"the password {'APPEARED' if leaked else 'did not appear'} in the error or the log"
    )
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
