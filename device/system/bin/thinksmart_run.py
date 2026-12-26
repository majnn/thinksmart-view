#!/usr/bin/env python3
"""Starts our long-running programs so that they need less memory and start faster.

r109 (2026-12-23, Claude). `python program.py` keeps the syntax tree of the whole program in memory for as long
as it runs (CPython frees it only when the script ends): 39 MB for the home page service, 54 MB for AI 讲题. And
because the installer keeps the code folders free of __pycache__, every start compiled everything again. Here
the program is loaded the way an import is: no syntax tree stays, and ready bytecode is used when there is some.
Measured on the 10" screen, 5-10 s after the start: home 71 -> 32 MB, music 65 -> 30, 讲题 82 -> 28, 设置后台
72 -> 30; time to the first answer: 讲题 3.3 -> 1.8 s, 设置后台 4.0 -> 1.8 s.

    python -B thinksmart_run.py /usr/local/bin/thinksmart-home.py [args]           in the units (ExecStart)
    python -B thinksmart_run.py -m thinksmart_client [args]                        a package, from its folder
    python -B thinksmart_run.py --prepare /usr/local/bin/thinksmart-home.py ...    as root (ExecStartPre=-+)

--prepare writes the bytecode of a program and of our modules next to it to /var/cache/thinksmart-pyc: only root
can write there, and it may be deleted at any time. Each file carries the hash of the source it was made from
(PEP 552, "checked hash") and Python compares the two at every start: missing, damaged, from another Python
version or made from any other source, the program is compiled as before. An update can never run old code.
"""
import os
import sys
from importlib.machinery import EXTENSION_SUFFIXES, ExtensionFileLoader, FileFinder, SourceFileLoader

CACHE = '/var/cache/thinksmart-pyc'
MODULES = 'thinksmart_'           # our modules that the programs import begin with this
CHECKED_HASH = b'\x03\0\0\0'      # PEP 552 flags: hash-based, compare it with the source


class ReadyLoader(SourceFileLoader):
    """Python's own loader, which also checks the bytecode against the source; the bytecode comes from CACHE."""

    def get_data(self, path):
        return super().get_data(CACHE + path if path.endswith('.pyc') else path)

    def set_data(self, path, data, *, _mode=0o666):
        """Never write from here: the programs do not run as root."""

    def get_code(self, fullname):
        try:
            return super().get_code(fullname)
        except (EOFError, TypeError, ValueError):     # damaged behind a good header
            path = self.get_filename(fullname)
            return self.source_to_code(self.get_data(path), path)


def _use_ready_code(folder, package=''):
    """Imports from our own folder (and from a package in it) go through ReadyLoader, all others stay as they are."""
    inside = os.path.join(folder, package, '') if package else ''

    def finder(path):
        here = os.path.realpath(path or os.getcwd())
        if here != folder and not (inside and os.path.join(here, '').startswith(inside)):
            raise ImportError('not ours')
        return FileFinder(path, (ExtensionFileLoader, EXTENSION_SUFFIXES), (ReadyLoader, ['.py']))

    sys.path_hooks.insert(0, finder)
    sys.path_importer_cache.clear()


def run(argv):
    """What `python program.py args` or `python -m package args` would run."""
    package = spec = None
    if argv[0] == '-m':
        from importlib.util import find_spec
        package, sys.path[0] = argv[1], os.path.realpath(os.getcwd())
        _use_ready_code(sys.path[0], package)
        spec = find_spec(package + '.__main__')
        loader, name, path = spec.loader, spec.name, spec.origin
        argv = [path] + argv[2:]
    else:
        path = os.path.abspath(argv[0])
        sys.path[0] = os.path.dirname(path)
        _use_ready_code(os.path.dirname(os.path.realpath(path)))
        loader, name = ReadyLoader('__main__', path), '__main__'
    code = loader.get_code(name)
    sys.argv[:] = argv
    main = type(sys)('__main__')
    main.__dict__.update(__file__=path, __cached__=None, __loader__=loader, __spec__=spec, __package__=package, __builtins__=__builtins__)
    sys.modules['__main__'] = main
    exec(code, main.__dict__)


def _sources(target):
    """All files of a package folder, or a program and our modules next to it."""
    if os.path.isdir(target):
        return [os.path.join(d, f) for d, _, files in os.walk(target) for f in sorted(files) if f.endswith('.py')]
    folder = os.path.dirname(target)
    return [target] + [os.path.join(folder, f) for f in sorted(os.listdir(folder)) if f.startswith(MODULES) and f.endswith('.py')]


def prepare(targets):
    """Compile what is missing or does not fit its source any more; the number of files written."""
    import marshal
    from importlib.util import MAGIC_NUMBER, cache_from_source, source_hash
    os.umask(0o022)
    written = 0
    for target in targets:
        for src in _sources(os.path.realpath(target)):
            ready = CACHE + cache_from_source(src)
            tmp = f'{ready}.{os.getpid()}'
            try:
                with open(src, 'rb') as f:
                    source = f.read()
                head = MAGIC_NUMBER + CHECKED_HASH + source_hash(source)
                try:
                    with open(ready, 'rb') as f:
                        if f.read(16) == head:
                            continue
                except OSError:
                    pass
                body = marshal.dumps(compile(source, src, 'exec', dont_inherit=True))
                os.makedirs(os.path.dirname(ready), exist_ok=True)
                with open(tmp, 'wb') as f:
                    f.write(head + body)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, ready)
                written += 1
            except (OSError, SyntaxError, ValueError) as exc:     # the program still starts, only not from here
                print(f'thinksmart_run: {os.path.basename(src)}: {type(exc).__name__}', file=sys.stderr)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return written


if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    if sys.argv[1] == '--prepare':
        prepare(sys.argv[2:])
    else:
        run(sys.argv[1:])
