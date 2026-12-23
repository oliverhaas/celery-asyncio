"""Record classic Celery for the tests in this directory.

Run this from the repository, with the classic release and not with this package:

    uv run --isolated --no-project --python 3.14 \\
        --with 'celery[django,msgpack,pytest,redis,sqlalchemy,tblib,yaml]==5.7.0' python tests/compat/record.py

See docs/development/compatibility.md.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parent.parent


def load_package():
    """Import this directory as ``tests.compat``, without the repository on the path: it has another kombu."""
    sys.path = [p for p in sys.path if Path(p or ".").resolve() not in {HERE, REPOSITORY}]
    sys.modules["tests"] = ModuleType("tests")
    spec = importlib.util.spec_from_file_location(
        "tests.compat", HERE / "__init__.py", submodule_search_locations=[str(HERE)]
    )
    sys.modules["tests.compat"] = package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)


def refuse_our_own_celery():
    import celery
    import kombu

    if celery.SERIES == "asyncio":
        sys.exit(f"{celery.__file__} is celery-asyncio. Record with a classic release, see the top of this file.")
    return {"celery": celery.__version__, "kombu": kombu.__version__}


def missing_modules(failed):
    """Return the modules that this package has too, but that could not be described for want of a dependency."""
    return [
        name
        for name in failed
        if any((REPOSITORY / name.replace(".", "/")).with_suffix(suffix).exists() for suffix in (".py", ""))
    ]


def write(name, data):
    """Write one entry per line, sorted, so that a new recording makes a short diff."""
    lines = (f"{json.dumps(key)}: {json.dumps(data[key], ensure_ascii=False, sort_keys=True)}" for key in sorted(data))
    path = HERE / "recorded" / f"{name}.json"
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", "utf-8")
    print(f"{path.relative_to(REPOSITORY)}: {len(data)} entries, {path.stat().st_size // 1024} KB")


def definitions():
    from tests.compat import surface

    api, failed = surface.describe_api()
    if missing := missing_modules(failed):
        sys.exit("\n".join(["Add what these modules need to --with:", *(f"  {m}: {failed[m]!r}" for m in missing)]))
    api.update({name: ["not importable", str(exc)] for name, exc in failed.items()})
    write("api", api)
    write("settings", surface.describe_settings())
    write("commands", surface.describe_commands())


def behaviour():
    from tests.compat import rows

    write("behaviour", {title: row.outcomes() for title, row in rows.load().items()})


PARTS = {part.__name__: part for part in (definitions, behaviour)}


def main(part=None):
    """Record one part, or start a process for each: the first one imports modules that register tasks."""
    load_package()
    from tests.compat import computer

    computer.hide()
    versions = refuse_our_own_celery()
    if part:
        PARTS[part]()
        return
    for name in PARTS:
        subprocess.run([sys.executable, __file__, name], check=True)
    write("versions", versions)


if __name__ == "__main__":
    main(*sys.argv[1:])
