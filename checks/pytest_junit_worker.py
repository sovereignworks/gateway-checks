"""Minimal pytest plugin preloaded by the Gateway in xdist workers."""
import os
from pathlib import Path
import sys

_trusted_worker_file = None


def pytest_addoption(pluginmanager):
    if not os.environ.get('PYTEST_XDIST_WORKER'):
        return

    import pytest

    registered = pluginmanager.get_plugin(__name__)
    _junit = sys.modules.get('checks.pytest_junit')
    junit_file = getattr(_junit, '__file__', None)
    if (_trusted_worker_file is None
            or registered is None
            or registered is not sys.modules.get(__name__)
            or Path(__file__).resolve() != _trusted_worker_file
            or not junit_file
            or Path(junit_file).resolve() != _trusted_worker_file.with_name('pytest_junit.py')):
        raise pytest.UsageError('Gateway xdist worker plugin path check failed')
    os.environ.pop('PYTEST_PLUGINS', None)

    config = _junit.load_target(os.environ.get('GATEWAY_TARGET_REPO', ''))
    root, pytest_root, paths = _junit.pytest_locations(config)
    source_paths, checkout_source_paths = _junit.pytest_source_paths(root, pytest_root)
    _, python_paths, names, _ = _junit.pytest_settings(config, root, pytest_root)
    for module in _junit.runner_plugins(root, names, [*python_paths, *checkout_source_paths]):
        if not pluginmanager.is_registered(module):
            pluginmanager.register(module)
    pluginmanager.register(
        _junit.stream_plugin(pytest, root, set(paths), source_paths, pytest_root=pytest_root, worker=True),
        'gateway-worker-stream',
    )
