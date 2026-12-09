"""Run the soapbot protocol v1 conformance suite.

Default mode starts the in-repository reference end on an ephemeral loopback port and
checks it — that is the CI form, where the point is "the contract and the reference
implementation still agree". Operator mode points the same suite at a real end:

    python scripts/check_protocol_conformance.py \
        --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN" \
        --send-test group:123456 --wait-event 30

Exit code 0 when no check failed, 1 otherwise, 2 for usage errors.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from soapbot.protocol.conformance import run_conformance
from soapbot.protocol.reference_end import ReferenceProtocolEnd


async def _against_reference(send_test: str, wait_event: float) -> dict:
    token = secrets.token_urlsafe(24)
    end = ReferenceProtocolEnd(token=token)
    await end.start()
    try:
        report = await run_conformance(
            end.url, token, send_test=send_test, wait_event=wait_event
        )
        return report.to_dict()
    finally:
        await end.stop()


async def _against_end(url: str, token: str, send_test: str, wait_event: float) -> dict:
    report = await run_conformance(url, token, send_test=send_test, wait_event=wait_event)
    return report.to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="", help="protocol end URL (default: reference end)")
    parser.add_argument("--token", default="", help="bearer token for --url")
    parser.add_argument(
        "--send-test",
        default="",
        help="group:<id> / private:<id> enables the side-effecting send check",
    )
    parser.add_argument(
        "--wait-event",
        type=float,
        default=0.0,
        help="seconds to wait for one message event (enables the event check)",
    )
    parser.add_argument("--json-out", default="", help="write the report to this path")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print expected vs observed per check to stderr (JSON stays on stdout)",
    )
    args = parser.parse_args(argv)

    if args.url:
        if not args.token:
            print("--token is required with --url", file=sys.stderr)
            return 2
        report = asyncio.run(
            _against_end(args.url, args.token, args.send_test, args.wait_event)
        )
    else:
        report = asyncio.run(_against_reference(args.send_test, args.wait_event))

    if args.verbose:
        for check in report["checks"]:
            print(
                f"{check['name']}: {check['status']}\n"
                f"  expected: {check.get('expected') or '(none)'}\n"
                f"  observed: {check.get('detail') or '(none)'}",
                file=sys.stderr,
            )
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
