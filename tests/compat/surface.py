"""Describe the API, the settings and the commands of the installed celery and kombu as plain lists.

The recorder runs this on classic Celery and the tests run it on this package,
so that both sides are described by the same code.
"""

import __future__

import ast
import builtins
import importlib
import inspect
import logging
import pkgutil
import types
from annotationlib import Format
from functools import cache
from pathlib import Path
from typing import TypeVar

PACKAGES = ("celery", "kombu")
NOT_PUBLIC = (TypeVar, logging.Logger, __future__._Feature)
SIMPLE = (str, int, float, bool, bytes, types.NoneType)
MADE_BY_PYTHON = (
    "__abstractmethods__ __annotate_func__ __annotations__ __annotations_cache__ __classcell__ "
    "__conditional_annotations__ __dataclass_fields__ __dataclass_params__ __dict__ __doc__ __firstlineno__ "
    "__match_args__ __module__ __orig_bases__ __parameters__ __qualname__ __replace__ __slots__ "
    "__static_attributes__ __weakref__"
)
ONLY_IN_PYTHON_2 = "__coerce__ __div__ __hex__ __nonzero__ __oct__"
NOT_CALLED_FROM_OUTSIDE = "__connection__ __del__ __eqhash__ __ident_func__ __ne__ __reduce_args__ __release_local__"
IGNORED_MEMBERS = frozenset(f"{MADE_BY_PYTHON} {ONLY_IN_PYTHON_2} {NOT_CALLED_FROM_OUTSIDE}".split())
ABOUT_THE_INSTALLATION = frozenset(
    "SERIES VERSION VERSION_BANNER SOFTWARE_INFO version_info "
    "SYSTEM IS_WINDOWS IS_macOS IS_PYPY splash_context library_properties greet NONE_ID textual_types".split(),
)
RECORDED_AS_SETTINGS = {"DEFAULTS", "NAMESPACES"}
AWAITABLE = ("Awaitable", "Coroutine", "AsyncIterator", "AsyncGenerator", "Task[", "asyncio.Future", "asyncio.Task")


def is_ours(name):
    """Whether a dotted name belongs to celery or kombu and not to another package."""
    return name.split(".")[0] in PACKAGES


def path_of(obj):
    """Return the dotted name; the metaclass of the bootsteps puts the module into ``__qualname__`` too."""
    return f"{obj.__module__}.{obj.__qualname__.removeprefix(f'{obj.__module__}.')}"


def class_name(cls):
    """Return the name, with its module if Python has another class of that name, such as ``TimeoutError``."""
    known = getattr(builtins, cls.__name__, cls)
    return cls.__name__ if known is cls else path_of(cls)


def value_text(value):
    """Return the value if it is plain data, and only its type if it is not.

    A default that comes from the locale is spelled "UTF-8" or "utf-8", so these two are the same.
    """
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is str and value.lower() == "utf-8":
        value = "utf-8"
    if type(value) in SIMPLE:
        text = repr(value)
        return text if len(text) <= 80 and not text.startswith(("'/", '"/')) else f"<{type(value).__name__}>"
    if isinstance(value, (tuple, list, set, frozenset)) and len(value) <= 40:
        parts = [value_text(v) for v in value]
        if isinstance(value, (set, frozenset)):
            parts.sort()
        if not any(p.startswith("<") for p in parts):
            return f"{type(value).__name__}({', '.join(parts)})"
    if isinstance(value, dict) and len(value) <= 40:
        parts = sorted(f"{value_text(k)}: {value_text(v)}" for k, v in value.items())
        if not any("<" in p for p in parts):
            return f"{type(value).__name__}({', '.join(parts)})"
    if inspect.isclass(value):
        return f"<class {class_name(value)}>"
    if inspect.isroutine(value):
        return f"<{getattr(value, '__name__', 'function')}()>"
    return f"<{type(value).__name__}>"


def parameters(func):
    """Return the parameters as strings, such as ``args=None`` and ``**options``, or None without a signature."""
    try:
        signature = inspect.signature(func, annotation_format=Format.STRING)
    except TypeError, ValueError:
        return None
    out, kinds = [], inspect.Parameter
    previous = None
    for p in signature.parameters.values():
        if previous is kinds.POSITIONAL_ONLY and p.kind is not previous:
            out.append("/")
        if p.kind is kinds.KEYWORD_ONLY and previous not in {kinds.KEYWORD_ONLY, kinds.VAR_POSITIONAL}:
            out.append("*")
        prefix = {kinds.VAR_POSITIONAL: "*", kinds.VAR_KEYWORD: "**"}.get(p.kind, "")
        default = "" if p.default is p.empty else f"={value_text(p.default)}"
        out.append(f"{prefix}{p.name}{default}")
        previous = p.kind
    if previous is kinds.POSITIONAL_ONLY:
        out.append("/")
    return out


def asyncness(func):
    """Return ``async`` if a call has to be awaited or iterated asynchronously, else an empty string.

    An ordinary function counts too if its annotation says so, or if each of its returns, or only some, call one.
    """
    for f in (func, inspect.unwrap(func)):
        if inspect.iscoroutinefunction(f) or inspect.isasyncgenfunction(f):
            return "async "
    returns = getattr(func, "__annotate__", None) and str(
        inspect.signature(func, annotation_format=Format.STRING).return_annotation,
    )
    if returns and returns.startswith(AWAITABLE):
        return "async "
    found = coroutines_returned(inspect.unwrap(func))
    return "async " if found and all(found) else "sometimes-async " if any(found) else ""


@cache
def coroutines_returned(func, depth=3):
    """Say for each ``return`` of an ordinary function if it calls an ``async def`` that is found by its name.

    Up to ``depth`` functions may be in between.
    """
    node = isinstance(func, types.FunctionType) and definitions_in(func.__code__.co_filename).get(
        func.__code__.co_firstlineno
    )
    if not node:
        return []
    inside = {inner.name for inner in own_nodes(node) if isinstance(inner, ast.AsyncFunctionDef)}

    def is_coroutine(returned):
        match returned:
            case ast.Call(func=ast.Name(id=name)):
                return name in inside or is_coroutine_function(func.__globals__.get(name), depth)
            case ast.Call(func=ast.Attribute(value=ast.Name(id="self" | "cls"), attr=name)):
                return is_coroutine_function(getattr(class_of(func), name, None), depth)
        return False

    return [is_coroutine(inner.value) for inner in own_nodes(node) if isinstance(inner, ast.Return)]


def is_coroutine_function(value, depth):
    """Whether this is an ``async def``, or a function that returns one."""
    value = inspect.unwrap(getattr(value, "__func__", value))
    return inspect.iscoroutinefunction(value) or (depth > 0 and any(coroutines_returned(value, depth - 1)))


def class_of(func):
    """Return the class that a method is defined in, or None."""
    return resolve(f"{func.__module__}.{func.__qualname__}".rpartition(".")[0])


def own_nodes(function):
    """Yield what is in a function, but not what is in the functions inside it."""
    todo = [*function.body]
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            todo += ast.iter_child_nodes(node)


@cache
def definitions_in(filename):
    """Return the functions of a source file by the line where Python says that they start."""
    path = Path(filename)
    tree = ast.parse(path.read_bytes()) if path.exists() else ast.Module([], [])
    functions = (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef))
    return {min(line.lineno for line in (node, *node.decorator_list)): node for node in functions}


def callable_entry(kind, func):
    params = parameters(func)
    if params is None:
        return ["builtin"]
    return [f"{asyncness(func)}{kind}", *params]


def member_entry(raw, name):
    if isinstance(raw, (staticmethod, classmethod)):
        return callable_entry(type(raw).__name__, raw.__func__)
    if inspect.isfunction(raw):
        return callable_entry("method", raw)
    if isinstance(raw, property):
        return ["property", "settable"] if raw.fset else ["property"]
    if type(raw).__name__ in {"cached_property", "class_property"}:
        return ["property", "settable"]
    if inspect.isdatadescriptor(raw) or name in ABOUT_THE_INSTALLATION:
        return ["attribute"]
    return ["attribute", value_text(raw)]


def class_entries(cls, path):
    """Yield the class with its bases, and its own members; inherited members are recorded at their own class."""
    yield path, ["class", *(path_of(base) for base in cls.__mro__[1:-1])]
    if not is_ours(cls.__module__):
        return
    for name, raw in vars(cls).items():
        if name in IGNORED_MEMBERS or (name.startswith("_") and not name.endswith("__")):
            continue
        if raw is None and name == "__hash__":
            continue
        member = f"{path}.{name}"
        if inspect.isclass(raw) and raw.__qualname__ == f"{cls.__qualname__}.{name}":
            yield from class_entries(raw, member)
        else:
            yield member, member_entry(raw, name)
    for name in getattr(cls, "__static_attributes__", ()):
        if not name.startswith("_") and name not in vars(cls):
            yield f"{path}.{name}", ["attribute"]


def dict_entries(path, value):
    """Yield one line per key of a table such as TRANSPORT_ALIASES, so that a lost key is one difference."""
    yield path, ["table"]
    for key, item in value.items():
        yield f"{path}[{key}]", ["value", value_text(item)]


def is_table(name, value):
    return name.isupper() and type(value) is dict and value and all(type(k) is str for k in value)


def name_entries(module, name, value):
    """Yield the entries for one public name of a module."""
    path = f"{module}.{name}"
    if type(value).__name__ == "Proxy":
        yield path, ["value", "<Proxy>"]
    elif inspect.isclass(value):
        yield from class_entries(value, path)
    elif inspect.isroutine(value):
        yield path, callable_entry("function", value)
    elif type(value).__name__ == "Signal":
        yield path, ["signal", *sorted(value.providing_args or ())]
    elif inspect.ismodule(value) or name in ABOUT_THE_INSTALLATION or name in RECORDED_AS_SETTINGS:
        yield path, ["value"]
    elif is_table(name, value):
        yield from dict_entries(path, value)
    else:
        yield path, ["value", value_text(value)]


def public_names(module, wanted=()):
    """Yield the names a module offers: ``__all__``, what it defines itself, and those of the ``wanted`` paths.

    What a module only imports for its own use is not part of its surface,
    unless it has no ``__all__`` that would say so.
    """
    listed = getattr(module, "__all__", None)
    for name in sorted({*(listed or ()), *dir(module)}):
        if name.startswith("_"):
            continue
        value = getattr(module, name, None)
        if name in (listed or ()):
            yield name, value
            continue
        if f"{module.__name__}.{name}" in wanted:
            yield name, value
            continue
        if inspect.ismodule(value) or isinstance(value, NOT_PUBLIC) or name == "TYPE_CHECKING":
            continue
        if getattr(value, "__module__", None) in {"typing", "collections.abc"}:
            continue
        home = getattr(value, "__module__", None) if inspect.isclass(value) or inspect.isroutine(value) else None
        if home is None or home == module.__name__ or (listed is None and is_ours(home)):
            yield name, value


def module_names():
    for package in PACKAGES:
        yield package
        root = importlib.import_module(package)
        for info in pkgutil.walk_packages(root.__path__, f"{package}.", onerror=lambda name: None):
            if not any(part.startswith("_") for part in info.name.split(".")):
                yield info.name


def describe_module(name, wanted=()):
    """Return ``{path: entry}`` for one module; an object with another home becomes a reference to it."""
    module = importlib.import_module(name)
    api = {name: ["module", *sorted(getattr(module, "__all__", ()))]}
    for public, value in public_names(module, wanted):
        path = f"{name}.{public}"
        is_object = inspect.isclass(value) or inspect.isfunction(value)
        if type(value).__name__ != "Proxy" and is_object and is_ours(value.__module__ or "") and path_of(value) != path:
            home = path_of(value)
            if resolve(home) is value:
                api[path] = ["same as", home]
                continue
        api.update(name_entries(name, public, value))
    return api


def resolve(path):
    """Return the object at a dotted path, or None."""
    parts = path.split(".")
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for part in parts[i:]:
            try:
                obj = getattr(obj, part)
            except AttributeError:
                return None
        return obj
    return None


def describe_api(wanted=()):
    """Return ``{path: entry}`` for all public modules, and the errors of those that cannot be imported.

    A ``wanted`` path is described even if the module only imports that name from elsewhere.
    """
    api, failed = {}, {}
    for name in module_names():
        try:
            api.update(describe_module(name, wanted))
        except Exception as exc:
            failed[name] = exc
    add_missing_homes(api)
    add_members_from_other_packages(api, wanted)
    return api, failed


def add_members_from_other_packages(api, wanted):
    """Add the ``wanted`` members that a class inherits from outside, such as those of ``dict``."""
    for path in set(wanted) - api.keys():
        owner, _, name = path.rpartition(".")
        cls = resolve(owner) if api.get(owner, [""])[0] == "class" else object
        home = next((base for base in cls.__mro__[:-1] if name in vars(base)), object)
        if home is not object and not is_ours(home.__module__):
            api[path] = member_entry(vars(home)[name], name)


def add_missing_homes(api):
    """Add the private classes that public ones inherit from, or their members would be recorded nowhere."""
    public = set(api)
    todo = [home for entry in api.values() if entry[0] in {"class", "same as"} for home in entry[1:]]
    while todo:
        home = todo.pop()
        if home in api or not is_ours(home):
            continue
        value = resolve(home)
        if inspect.isclass(value):
            entries = dict(class_entries(value, home))
            api.update(entries)
            todo += entries[home][1:]
        elif value is not None:
            api[home] = callable_entry("function", value)
    for path in api.keys() - public:
        api[path] = ["private", *api[path]]


def describe_settings():
    from celery.app import defaults

    old_names = {}
    for old, new in defaults._TO_NEW_KEY.items():
        old_names.setdefault(new, set()).add(old)
    settings = {}
    for name, option in defaults.flatten(defaults.NAMESPACES):
        settings[name] = {
            "default": value_text(option.default),
            "type": getattr(option.type, "__name__", option.type),
            "old": sorted(old_names.get(name, ())),
        }
    return settings


def command_entries(command, path):
    import click

    is_group = isinstance(command, click.Group)
    entry = ["group" if is_group else "command"]
    entry += [flag for flag in ("allow_extra_args", "ignore_unknown_options") if getattr(command, flag, False)]
    entry += [flag for flag in ("hidden", "deprecated") if getattr(command, flag, False)]
    yield path, entry
    for param in command.params:
        yield from parameter_entries(param, path)
    if is_group:
        for name, sub in sorted(command.commands.items()):
            yield from command_entries(sub, f"{path} {name}")


def parameter_entries(param, path):
    kind = param.param_type_name
    names = (
        sorted([*param.opts, *param.secondary_opts], key=lambda n: (-len(n), n)) if kind == "option" else [param.name]
    )
    entry = [kind, param.name, *names[1:], f"type={param.type.name}"]
    default = param.default
    if default is not None and "UNSET" not in repr(default) and not (default is False and param.type.name == "boolean"):
        entry.append(f"default={value_text(default)}")
    choices = getattr(param.type, "choices", None)
    if choices:
        entry.append(f"choices={', '.join(map(str, choices))}")
    if param.nargs != 1:
        entry.append(f"nargs={param.nargs}")
    if param.envvar:
        entry.append(f"envvar={param.envvar}")
    entry += [flag for flag in ("is_flag", "multiple", "count", "required", "hidden") if getattr(param, flag, False)]
    yield f"{path} {names[0]}", entry


def describe_commands():
    from celery.bin.celery import celery

    return dict(command_entries(celery, "celery"))
