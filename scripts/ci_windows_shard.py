"""Partition the Windows collection by module, using measured slow-test costs."""

import hashlib
import os
from collections import Counter

import pytest

# Extra seconds from the slowest pytest phases in run 47264231592. Other
# cases start with an estimated 0.20 seconds; new files are included normally.
SLOW_SECONDS = {
    'test_actual_fill_broker_proof': 20, 'test_audit_remediation_20261110': 14,
    'test_durable_readback_monetary_proof': 5, 'test_guarded_entry_durable_receipts': 7,
    'test_news_ingest_http': 8, 'test_ollama_safety_gate': 5,
    'test_owner_strategy_controls': 7, 'test_p1_execution_advisory_recovery': 4,
    'test_p6_portfolio_and_reservations': 4, 'test_p7_atomic_dispatch_lifecycle': 16,
    'test_product_installer': 16, 'test_switch_mt5_account': 8,
    'test_versioning': 4, 'test_w6_gate_downgrade': 5,
}


def pytest_collection_modifyitems(config, items):
    shard = os.environ['WINDOWS_TEST_SHARD']
    if shard not in {'1', '2', '3'}:
        raise pytest.UsageError('expected WINDOWS_TEST_SHARD 1, 2 or 3')
    counts = Counter(i.path for i in items)
    weights = {p: n + 5 * SLOW_SECONDS.get(p.stem, 0) for p, n in counts.items()}
    loads = [0, 0, 0]
    groups = {}
    for path in sorted(counts, key=lambda p: (-weights[p], p.as_posix())):
        group = min(range(3), key=loads.__getitem__)
        groups[path] = group + 1
        loads[group] += weights[path]
    if not all(loads):
        raise pytest.UsageError('empty Windows shard')
    keep, drop = [], []
    for item in items:
        (keep if groups[item.path] == int(shard) else drop).append(item)
    digest = hashlib.sha256('\n'.join(i.nodeid for i in items).encode()).hexdigest()
    print(f'Windows shard {shard}: {len(keep)}/{len(items)}, collection={digest}')
    config.hook.pytest_deselected(items=drop)
    items[:] = keep
