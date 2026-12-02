"""Run selected pytest files and send outcomes to pair's inherited stream."""
from importlib import import_module
from importlib.machinery import PathFinder
from importlib.util import find_spec, module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from checks.targets import load_target

WORKER_PLUGIN = 'checks.pytest_junit_worker'
TRUSTED_WORKER_PLUGIN = Path(__file__).resolve().with_name('pytest_junit_worker.py')


def selected_files(root, selection):
    if selection is None:
        raise ValueError('GATEWAY_SELECTED_TESTS is required')
    return validate_selected_files(root, json.loads(selection))


def validate_selected_files(root, names):
    if (not isinstance(names, (list, tuple)) or not names or
            not all(isinstance(name, str) for name in names)):
        raise ValueError('expected a nonempty list of selected pytest files')
    for name in names:
        path = Path(name)
        if (path.is_absolute() or '..' in path.parts or path.as_posix() != name or
                '::' in name or path.suffix != '.py' or
                not (root / path).resolve().is_relative_to(root) or not (root / path).is_file()):
            raise ValueError(f'invalid selected pytest file: {name!r}')
    return sorted(set(names))


def group_test_files(root, paths, *, package_settings=None):
    deselected_files = {
        root / 'packages' / name / entry
        for name, settings in (package_settings or {}).items()
        for entry in settings.deselect
        if '::' not in entry
    }
    groups = {}
    for name in paths:
        parts = Path(name).parts
        if len(parts) < 3 or parts[0] != 'packages':
            raise ValueError(f'selected pytest file must be under packages/<name>: {name!r}')
        package = root.joinpath(*parts[:2])
        if not (root / name).resolve().is_relative_to(package):
            raise ValueError(f'selected pytest file resolves outside its package: {name!r}')
        if root / name in deselected_files:
            continue
        groups.setdefault(package, []).append(name)
    return groups


def validate_collection(root, selected, paths):
    if any(not path.resolve().is_relative_to(root) for path in paths):
        raise ValueError('pytest collected a file outside the checkout')
    collected = {path.relative_to(root).as_posix() for path in paths}
    if not collected.issubset(selected):
        raise ValueError('pytest collected a file that was not requested')


def configure_environment(env):
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)


def package_source_paths(root):
    paths = []
    for package in sorted(root.glob('packages/*')):
        for directory in (package / 'src', package):
            if directory.is_dir() and directory.resolve().is_relative_to(root):
                paths.append(directory)
    return paths


def reject_checkout_plugin(root, name, spec):
    if spec is not None:
        paths = [spec.origin, *(spec.submodule_search_locations or ())]
        if any(path and Path(path).resolve().is_relative_to(root) for path in paths):
            raise ValueError(f'pytest plugin {name!r} resolves inside the target checkout')


def runner_plugins(root, names, source_paths):
    plugins = []
    for name in names:
        search_path = [*(str(path) for path in source_paths), *sys.path]
        components = name.split('.')
        for end in range(1, len(components) + 1):
            module_name = '.'.join(components[:end])
            # Inspect the future search path without importing a target package.
            if search_path is not None:
                candidate = PathFinder.find_spec(module_name, search_path)
                reject_checkout_plugin(root, name, candidate)
                search_path = None if candidate is None else candidate.submodule_search_locations

            # Any parent needed by find_spec has already been checked and imported.
            spec = find_spec(module_name)
            if spec is None:
                raise ValueError(f'pytest plugin {name!r} is not importable from the runner')
            reject_checkout_plugin(root, name, spec)
            module = import_module(module_name)
        origin = getattr(module, '__file__', None)
        if not origin or module.__name__ != name:
            raise ValueError(f'pytest plugin {name!r} must be a runner module with a file')
        if Path(origin).resolve().is_relative_to(root):
            raise ValueError(f'pytest plugin {name!r} resolves inside the target checkout')
        plugins.append(module)
    return plugins


def pytest_settings(config, root, pytest_root):
    options = config.ini_options
    plugins = config.plugins
    deselect = ()
    python_root = root
    if config.packages is not None:
        options = {'testpaths': ('tests',), **options}
        package = config.packages.get(pytest_root.name)
        if package is not None:
            options.update(package.ini_options)
            plugins = tuple(dict.fromkeys((*plugins, *package.plugins)))
            deselect = package.deselect
            if 'pythonpath' in package.ini_options:
                python_root = pytest_root
    python_paths = [python_root / path for path in options.get('pythonpath', ())]
    if python_root != root and any(not path.resolve().is_relative_to(python_root) for path in python_paths):
        raise ValueError('package pythonpath resolves outside the package')
    return options, python_paths, plugins, deselect


def write_ini(ini, options, python_paths):
    with ini.open('x', encoding='utf-8') as stream:
        print('[pytest]', file=stream)
        for key, value in options.items():
            if key == 'pythonpath':
                print(f"pythonpath = {shlex.join(str(path) for path in python_paths)}", file=stream)
            elif key == 'testpaths':
                print(f'testpaths = {shlex.join(value)}', file=stream)
            elif isinstance(value, str):
                print(f'{key} = {value}', file=stream)
            else:
                print(f'{key} =', file=stream)
                for line in value:
                    print(f'    {line}', file=stream)


def xdist_arguments(root):
    # This runs in the package venv before adding target source directories to sys.path.
    reject_checkout_plugin(root, 'xdist', find_spec('xdist'))
    try:
        import_module('xdist')
    except ImportError:
        return ()
    return ('-n', 'auto', '--dist', 'loadgroup')


def preload_worker_plugin(channel, name, worker_path):
    # Execnet runs this function's source before xdist starts pytest in the worker.
    from importlib.util import module_from_spec, spec_from_file_location
    import os
    from pathlib import Path
    import sys

    import pytest

    worker_file = Path(worker_path)
    modules = (
        ('checks', worker_file.with_name('__init__.py')),
        ('checks.targets', worker_file.with_name('targets.py')),
        ('checks.pytest_junit', worker_file.with_name('pytest_junit.py')),
        (name, worker_file),
    )
    for module_name, path in modules:
        module = sys.modules.get(module_name)
        origin = path if module is None else getattr(module, '__file__', None)
        if origin is None or Path(origin).resolve() != path:
            raise pytest.UsageError(f'xdist worker requires trusted module {module_name!r} at {path}')
        if module is None:
            spec = spec_from_file_location(module_name, path)
            module = module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            parent, _, attribute = module_name.rpartition('.')
            if parent:
                setattr(sys.modules[parent], attribute, module)

    module._trusted_worker_file = worker_file
    os.environ['PYTEST_PLUGINS'] = name


def pytest_argv(root, ini, names, paths, deselect=(), *, xdist=()):
    argv = [
        '-c', str(ini), '--rootdir', str(root), '--confcutdir', str(root),
        '--import-mode=importlib', '-p', 'no:cacheprovider',
    ]
    for name in names:
        argv.extend(('-p', name))
    argv.extend(f'--deselect={node}' for node in deselect if '::' in node)
    return [*argv, *xdist, '--', *paths]


def load_root_conftest(root, manager):
    path = root / 'conftest.py'
    if not path.is_file():
        return
    if not path.resolve().is_relative_to(root):
        raise ValueError('root conftest resolves outside the checkout')
    spec = spec_from_file_location('_gateway_root_conftest', path)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    manager.register(module, str(path))


def stream_plugin(pytest, root, selected, source_paths, *, pytest_root=None, worker=False):
    pytest_root = root if pytest_root is None else pytest_root
    sources = [str(path) for path in source_paths]

    class StreamPlugin:
        def __init__(self):
            self.cases = {}
            self.original_nodeids = {}
            self.crash_report = None
            self.collection_errors = []
            self.internal_errors = []

        @pytest.hookimpl(tryfirst=True)
        def pytest_load_initial_conftests(self):
            if pytest_root == root:
                # Register runner plugins before adding checkout sources.
                sys.path[:0] = sources

        @pytest.hookimpl(specname='pytest_load_initial_conftests')
        def pytest_load_package_setup(self, early_config):
            if pytest_root != root:
                # Run after pytest adds INI pythonpath entries and before it loads package fixtures.
                offset = len(early_config.getini('pythonpath'))
                sys.path[offset:offset] = sources
                # The package confcutdir excludes the protected checkout-wide hooks.
                load_root_conftest(root, early_config.pluginmanager)

        @pytest.hookimpl(tryfirst=True)
        def pytest_collection_modifyitems(self, items):
            if worker:
                # Capture identities before loadgroup appends its scheduling suffix.
                self.original_nodeids = {id(item): item.nodeid for item in items}

        @pytest.hookimpl(tryfirst=True)
        def pytest_collection_finish(self, session):
            try:
                validate_collection(root, selected, {item.path for item in session.items})
            except ValueError as exc:
                if worker:
                    session.config.workeroutput['gateway_collection_error'] = str(exc)
                raise pytest.UsageError(str(exc)) from exc

        @pytest.hookimpl(optionalhook=True)
        def pytest_xdist_newgateway(self, gateway):
            gateway.remote_exec(
                preload_worker_plugin, name=WORKER_PLUGIN, worker_path=str(TRUSTED_WORKER_PLUGIN),
            ).waitclose()

        @pytest.hookimpl(optionalhook=True, tryfirst=True)
        def pytest_handlecrashitem(self, crashitem, report):
            if worker or report.nodeid != crashitem or report.when != '???' or not report.failed:
                return

            local_file, separator, name = crashitem.partition('::')
            file = (pytest_root.relative_to(root) / local_file).as_posix()
            if file not in selected:
                raise pytest.UsageError('xdist report has no collected test identity')

            # Loadgroup appends @group after the test name and any parameter ID.
            group_start = name.find('@', name.rfind(']') + 1)
            nodeid = crashitem if group_start < 0 else local_file + separator + name[:group_start]
            identity = (nodeid, file, nodeid.removeprefix(local_file + '::'))
            self.crash_report = (report, identity)

        @pytest.hookimpl(optionalhook=True, specname='pytest_testnodedown')
        def pytest_xdist_worker_down(self, error):
            # Worker option parsing happens before xdist can send workeroutput.
            if error is not None and 'Gateway xdist worker plugin path check failed' in str(error):
                raise pytest.UsageError(str(error))

        @pytest.hookimpl(optionalhook=True)
        def pytest_testnodedown(self, node, error=None):
            if error is not None:
                self.pytest_xdist_worker_down(error)
            # xdist sends workeroutput on session finish, including on a worker UsageError.
            message = getattr(node, 'workeroutput', {}).get('gateway_collection_error')
            if message:
                raise pytest.UsageError(message)

        def pytest_collectreport(self, report):
            if not worker and report.failed:
                self.collection_errors.append(getattr(report, 'longreprtext', ''))

        def pytest_internalerror(self, excrepr):
            if not worker:
                self.internal_errors.append(str(excrepr))

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            report = outcome.get_result()
            nodeid = self.original_nodeids.get(id(item), item.nodeid)
            file = item.path.relative_to(root).as_posix()
            local_file = item.path.relative_to(pytest_root).as_posix()
            report.gateway_case = (nodeid, file, nodeid.removeprefix(local_file + '::'))

        def pytest_runtest_logreport(self, report):
            if worker:
                return
            crash = self.crash_report is not None and self.crash_report[0] is report
            if crash:
                _, identity = self.crash_report
                self.crash_report = None
            else:
                identity = getattr(report, 'gateway_case', None)
            if identity is None:
                if getattr(report, 'node', None) is not None:
                    raise pytest.UsageError('xdist report has no collected test identity')
                return
            nodeid, file, name = identity
            case = self.cases.setdefault(nodeid, {
                'file': file,
                'classname': file.removesuffix('.py').replace('/', '.'),
                'name': name,
                'outcomes': [],
            })
            if crash:
                case['outcomes'][:] = [['failure', report.longreprtext]]
            elif report.failed:
                kind = 'failure' if report.when == 'call' else 'error'
                case['outcomes'].append([kind, report.longreprtext])
            elif report.skipped:
                case['outcomes'].append(['skipped', report.longreprtext])

    return StreamPlugin()


def pytest_locations(config):
    pytest_root = root = Path.cwd().resolve()
    if config.packages is not None:
        checkout = os.environ.get('GATEWAY_CHECKOUT_ROOT')
        if not checkout:
            raise ValueError('GATEWAY_CHECKOUT_ROOT is required for package tests')
        root = Path(checkout).resolve()
        package_dir = os.environ.get('GATEWAY_PYTEST_PACKAGE_DIR')
        if package_dir is not None:
            project_env = os.environ.get('UV_PROJECT_ENVIRONMENT')
            if not project_env or Path(sys.prefix).resolve() != Path(project_env).resolve():
                raise RuntimeError('pytest requires the uv project environment')
            pytest_root = Path(package_dir).resolve()
        if pytest_root.parent != root / 'packages':
            raise ValueError('pytest must start in a package directory')
        if package_dir is not None:
            os.chdir(pytest_root)
    paths = selected_files(root, os.environ.get('GATEWAY_SELECTED_TESTS'))
    return root, pytest_root, paths


def pytest_source_paths(root, pytest_root):
    checkout_source_paths = package_source_paths(root)
    source_paths = checkout_source_paths
    if pytest_root != root:
        checkout_source_paths.sort(key=lambda path: not path.is_relative_to(pytest_root))
        source_paths = [
            path for path in checkout_source_paths
            if path.is_relative_to(pytest_root) and path.resolve().is_relative_to(pytest_root)
        ]
    return source_paths, checkout_source_paths


def main(sink):
    fd, nonce = sink.split(':', 1)
    config = load_target(os.environ.get('GATEWAY_TARGET_REPO', ''))
    root, pytest_root, paths = pytest_locations(config)
    prefix = pytest_root.relative_to(root)
    arguments = [Path(path).relative_to(prefix).as_posix() for path in paths]
    configure_environment(os.environ)

    source_paths, checkout_source_paths = pytest_source_paths(root, pytest_root)
    options, python_paths, names, deselect = pytest_settings(config, root, pytest_root)

    import pytest

    xdist = xdist_arguments(root) if os.environ.get('GATEWAY_PYTEST_PACKAGE_DIR') else ()
    if xdist:
        names = tuple(dict.fromkeys(('xdist.plugin', *names)))
    extra_plugins = runner_plugins(root, names, [*python_paths, *checkout_source_paths])
    plugin = stream_plugin(pytest, root, set(paths), source_paths, pytest_root=pytest_root)
    with tempfile.TemporaryDirectory(prefix='gateway-pytest-') as directory:
        ini = Path(directory) / 'pytest.ini'
        write_ini(ini, options, python_paths)
        # Register the verified modules before -p can resolve a setuptools entry-point alias.
        argv = pytest_argv(pytest_root, ini, names, arguments, deselect, xdist=xdist)
        result = pytest.main(argv, plugins=[*extra_plugins, plugin])
    if plugin.internal_errors:
        return int(pytest.ExitCode.INTERNAL_ERROR)
    if plugin.collection_errors:
        return int(pytest.ExitCode.INTERRUPTED)
    if result in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        with os.fdopen(int(fd), 'w', encoding='utf-8') as stream:
            json.dump({'nonce': nonce, 'cases': list(plugin.cases.values())}, stream)
    return int(result)


def __getattr__(name):
    if name == 'reject_package_metadata':
        from checks.pair import reject_package_metadata
        return reject_package_metadata
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: pytest_junit.py FD:NONCE')
    raise SystemExit(main(sys.argv[1]))
