#!/usr/bin/env python3
"""Small RTS/DTR smoke test for radio PTT serial adapters.

Install pyserial first:
  /opt/539taxi/app/.venv/bin/pip install pyserial
"""

import argparse
import time

import serial


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default="/dev/radio_ptt")
    parser.add_argument("--line", choices=("RTS", "DTR"), default="RTS")
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--invert", action="store_true")
    args = parser.parse_args()

    with serial.Serial(args.device, baudrate=9600, timeout=0.2) as port:
        def set_line(active: bool) -> None:
            value = not active if args.invert else active
            if args.line == "RTS":
                port.rts = value
            else:
                port.dtr = value

        print(f"{args.device} {args.line}: ON for {args.seconds}s")
        set_line(True)
        time.sleep(args.seconds)
        set_line(False)
        print(f"{args.device} {args.line}: OFF")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

