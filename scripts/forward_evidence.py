"""Offline-only session report from normalized execution chains on stdin."""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from forex_ai.execution.forward_evidence import MAX_EXPORT_BYTES, summarize_forward


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('digest', 'sha', 'account', 'pin'):
        parser.add_argument('--' + key, dest='expected_' + key, required=True)
    for key in ('not-before', 'as-of'):
        parser.add_argument('--' + key, required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    try:
        report = summarize_forward(sys.stdin.buffer.read(MAX_EXPORT_BYTES + 1), **vars(args))
    except (OSError, ValueError, ArithmeticError, TypeError, RecursionError):
        print('INVALID_FORWARD_EVIDENCE', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
