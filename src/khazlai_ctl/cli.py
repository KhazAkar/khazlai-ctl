"""Command line entry points."""

import argparse
import json
import platform
import shutil
import sys

from . import doctor


def _doctor(args) -> int:
    try:
        os_release = platform.freedesktop_os_release()
    except OSError as exc:
        print(f"khazlai: cannot read os-release: {exc}",
              file=sys.stderr)
        return 1
    report = doctor.build_report(os_release, platform.release(),
                                 shutil.which)
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    print(f"OS: {report['os']['id'] or '?'} "
          f"{report['os']['version_id'] or '?'}")
    print(f"Kernel: {report['kernel']}")
    for name, path in report["executables"].items():
        print(f"{name}: {path or 'not found'}")
    print("Support status: not evaluated")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="khazlai")
    sub = parser.add_subparsers(dest="command", required=True)
    doc = sub.add_parser("doctor", help="report host facts")
    doc.add_argument("--json", action="store_true",
                     help="emit machine-readable JSON")
    doc.set_defaults(func=_doctor)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
