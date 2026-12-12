"""Publish the source fixture for browser_path_walkthrough.mjs into a new temporary store."""

import json
from pathlib import Path
import sys
import time

from atlas.store import ProjectStore


def publish(directory):
    """Write local source, wait for its real Atlas snapshot, and record raw addresses."""
    source = directory / 'source'
    source.mkdir()
    (source / 'orders.py').write_text('''def plan_order(order):
    """Проверяет заказ и сохраняет результат."""
    if order:
        validate_order(order)
    record_order(order)

def validate_order(order):
    """Сверяет состав заказа."""
    inspect_line(order)

def inspect_line(order):
    """Проверяет отдельную строку заказа."""
    return order

def record_order(order):
    """Записывает результат проверки."""
    return order
''', encoding='utf-8')
    store = ProjectStore(directory / 'state')
    try:
        registered = store.add(str(source))
        job_id = registered['job']['id']
        deadline = time.monotonic() + 90
        while store.active_job and time.monotonic() < deadline:
            time.sleep(.05)
        job = store.jobs[job_id]
        if job['status'] != 'completed':
            raise RuntimeError(job)
        project_id = registered['project']['id']
        _, graph = store.comparison_snapshot(project_id)
        expected = {'plan_order', 'validate_order', 'inspect_line', 'record_order'}
        nodes = {}
        for node in graph['nodes']:
            label = node['label'].strip('.()')
            if node.get('file') == 'orders.py' and label in expected:
                nodes[label] = node['id']
        if nodes.keys() != expected:
            raise RuntimeError('Expected all four source declarations in the published snapshot')
        context = {'projectId': project_id, 'nodes': nodes, 'snapshotId': graph['metadata']['snapshotId']}
        (directory / 'context.json').write_text(json.dumps(context), encoding='utf-8')
    finally:
        store.close()


if __name__ == '__main__':
    publish(Path(sys.argv[1]))
