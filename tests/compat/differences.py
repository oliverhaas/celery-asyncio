"""Compare two descriptions made by surface.py and return each difference as one line of text."""

GONE = "gone"
CALLABLE = {"method", "classmethod", "staticmethod", "function", "class", "builtin"}
DATA = {"attribute", "property", "value"}
MODULE = {"module", "not importable"}
ASYNC = {"": "no longer async", "async": "became async", "sometimes-async": "can return a coroutine"}


def split_parameters(params):
    """Return the named parameters with their default and position, and whether ``*args`` and ``**kwargs`` are taken."""
    named, stars = {}, set()
    keyword_only = False
    positional_only = params.index("/") if "/" in params else 0
    for i, text in enumerate(params):
        if text == "/":
            continue
        if text.startswith("*"):
            keyword_only = keyword_only or not text.startswith("**")
            if text != "*":
                stars.add("**" if text.startswith("**") else "*")
            continue
        name, has_default, default = text.partition("=")
        kind = "keyword-only" if keyword_only else "positional-only" if i < positional_only else "normal"
        named[name] = (kind, default if has_default else None)
    return named, stars


def compare_parameters(classic, ours):
    """Yield what a caller of the classic function can no longer do."""
    old, old_stars = split_parameters(classic)
    new, new_stars = split_parameters(ours)
    renamed = renamed_parameters(old, new)
    for name, new_name in renamed.items():
        yield f"parameter {name} renamed to {new_name}"
    old = {renamed.get(name, name): value for name, value in old.items()}
    lost = [name for name in old if name not in new and name not in {"self", "cls"}]
    if lost:
        swallowed = ", swallowed by **kwargs" if "**" in new_stars else ""
        yield f"{'parameter' if len(lost) == 1 else 'parameters'} {', '.join(lost)} gone{swallowed}"
    for name, (kind, default) in old.items():
        if name not in new:
            continue
        new_kind, new_default = new[name]
        if new_kind not in {kind, "normal"}:
            yield f"parameter {name} is now {new_kind}"
        if default != new_default and default is not None:
            yield f"default of {name}: {default} -> {'none, now required' if new_default is None else new_default}"
    for star in sorted(old_stars - new_stars):
        yield f"no longer takes {star}{'args' if star == '*' else 'kwargs'}"
    for name, (_, default) in new.items():
        if name not in old and default is None and name not in {"self", "cls"}:
            yield f"new required parameter {name}"
    positional = [name for name, (kind, _) in old.items() if kind != "keyword-only"]
    still_there = [name for name in positional if name in new and new[name][0] != "keyword-only"]
    new_positional = [name for name, (kind, _) in new.items() if kind != "keyword-only"]
    if new_positional[: len(still_there)] != still_there:
        yield f"positional order: {', '.join(positional)} -> {', '.join(new_positional)}"


def renamed_parameters(old, new):
    """Return ``{old name: new name}`` for parameters that changed their name and nothing else."""
    if len(old) > len(new):
        return {}
    pairs = zip(old.items(), new.items(), strict=False)
    return {
        name: new_name
        for (name, value), (new_name, new_value) in pairs
        if name not in new
        and new_name not in old
        and value == new_value
        and {name, new_name}.isdisjoint({"self", "cls"})
    }


def compare_entry(classic, ours):
    """Yield the differences of one name; ``classic`` and ``ours`` are entries of the same path."""
    (*waiting, kind), (*new_waiting, new_kind) = classic[0].split(" "), ours[0].split(" ")
    if kind == "signal" and new_kind == "signal":
        for argument in classic[1:]:
            if argument not in ours[1:]:
                yield f"signal argument {argument} gone"
        return
    if {kind, new_kind} <= DATA:
        yield from compare_value(classic, ours)
        return
    if not ({kind, new_kind} <= CALLABLE) or "class" in {kind, new_kind}:
        if kind != new_kind:
            yield f"{kind} -> {new_kind}"
        return
    if kind in {"classmethod", "staticmethod"} and new_kind not in {"classmethod", "staticmethod"}:
        yield f"{kind} -> {new_kind}"
    if waiting != new_waiting:
        yield ASYNC["".join(new_waiting)]
    if "builtin" not in {kind, new_kind}:
        yield from compare_parameters(classic[1:], ours[1:])


def compare_value(classic, ours):
    if classic[0] == "property" and "settable" in classic and ours[0] == "property" and "settable" not in ours:
        yield "can no longer be set"
    if "property" not in {classic[0], ours[0]} and classic[1:] and ours[1:] and classic[1] != ours[1]:
        yield f"value {classic[1]} -> {ours[1]}"


class Api:
    """The recorded or the installed API, with references and inherited members resolved."""

    def __init__(self, entries):
        self.private = {path for path, entry in entries.items() if entry[0] == "private"}
        self.entries = {path: entry[1:] if path in self.private else entry for path, entry in entries.items()}
        self.own_members = {}
        for path in self.entries:
            owner, _, name = path.rpartition(".")
            if self.is_class(owner):
                self.own_members.setdefault(owner, []).append(name)

    def is_class(self, path):
        return self.entries.get(path, ("",))[0] == "class"

    def home(self, path):
        """Return the path an object is described at, or None if there is no such name."""
        entry = self.entries.get(path)
        return entry and (entry[1] if entry[0] == "same as" else path)

    def bases(self, path):
        return self.entries[path][1:]

    def members(self, path):
        """Return ``{name: entry}`` with everything a class has, the nearest definition first."""
        found = {}
        for owner in (path, *(b for b in self.bases(path) if self.is_class(b))):
            for name in self.own_members.get(owner, ()):
                found.setdefault(name, self.entries[f"{owner}.{name}"])
        return found


def compare_apis(classic, ours):
    """Return the sorted differences ``path: text`` of two descriptions from surface.describe_api."""
    return sorted(f"{path}: {text}" for path, text in ApiComparison(Api(classic), Api(ours)).run())


class ApiComparison:
    def __init__(self, classic, ours):
        self.classic = classic
        self.ours = ours
        self.compared = set()

    def run(self):
        classic, ours = self.classic, self.ours
        gone = set()
        for path in sorted(classic.entries, key=lambda p: (classic.home(p) != p, p)):
            owner = path.rpartition(".")[0]
            if path in classic.private or classic.is_class(owner):
                continue
            if owner in gone or path.partition("[")[0] in gone:
                gone.add(path)
            elif path not in ours.entries:
                gone.add(path)
                yield path, f"module {GONE}" if classic.entries[path][0] in MODULE else GONE
            elif classic.entries[path][0] == "not importable":
                yield path, f"not compared, the recorder could not import it ({classic.entries[path][1]})"
            else:
                yield from self.compare(path)

    def compare(self, path):
        home, our_home = self.classic.home(path), self.ours.home(path)
        if (home, our_home) in self.compared:
            return
        self.compared.add((home, our_home))
        entry, our_entry = self.classic.entries[home], self.ours.entries[our_home]
        if entry[0] == our_entry[0] == "class":
            yield from self.compare_class(path, home, our_home)
        elif entry[0] == our_entry[0] == "module":
            for name in entry[1:]:
                if our_entry[1:] and name not in our_entry and f"{path}.{name}" in self.ours.entries:
                    yield f"{path}.{name}", "no longer in __all__"
        else:
            for text in compare_entry(entry, our_entry):
                yield path, text

    def compare_class(self, path, home, our_home):
        """Yield the differences of a class; one that both sides inherit from a public base is only reported there."""
        lost = self.lost_bases(home, our_home)
        for base in lost:
            if not any(base in self.classic.bases(b) for b in lost if self.classic.is_class(b)):
                yield path, f"base class {base} gone"
        bases = [b for b in self.classic.bases(home) if self.classic.is_class(b) and b not in self.classic.private]
        inherited = {difference for base in bases for difference in self.member_differences(base)}
        redefined = {*self.classic.own_members.get(home, ()), *self.ours.own_members.get(our_home, ())}
        for name, text in self.member_differences(home, our_home):
            if name in redefined or (name, text) not in inherited:
                yield f"{path}.{name}", text

    def lost_bases(self, home, our_home):
        ours = {base.rpartition(".")[2] for base in (our_home, *self.ours.bases(our_home))}
        return [base for base in self.classic.bases(home) if base.rpartition(".")[2] not in ours]

    def member_differences(self, home, our_home=None):
        our_home = our_home or self.ours.home(home)
        if not self.ours.is_class(our_home):
            return []
        members, our_members = self.classic.members(home), self.ours.members(our_home)
        if not {"__init__", "__new__"} & members.keys() and "__init__" in our_members:
            members["__init__"] = ["method", "self"]
        found = []
        for name, entry in members.items():
            our_entry = our_members.get(name)
            texts = compare_entry(entry, our_entry) if our_entry else [GONE]
            found += [(name, text) for text in texts]
        return found


def compare_settings(classic, ours):
    """Return the sorted differences ``name: text`` of two descriptions from surface.describe_settings."""
    found = []
    for name, setting in classic.items():
        if name not in ours:
            found.append(f"{name}: {GONE}")
            continue
        found += [
            f"{name}: {what} {setting[what]} -> {ours[name][what]}"
            for what in ("default", "type")
            if setting[what] != ours[name][what]
        ]
        found += [f"{name}: old name {old} {GONE}" for old in setting["old"] if old not in ours[name]["old"]]
    return sorted(found)


def compare_commands(classic, ours):
    """Return the sorted differences ``command line: text`` of two descriptions from surface.describe_commands."""
    found = []
    gone = set()
    for path, entry in sorted(classic.items()):
        owner = path.rpartition(" ")[0]
        if owner in gone:
            gone.add(path)
        elif path not in ours:
            gone.add(path)
            found.append(f"{path}: {GONE}")
        else:
            found += [f"{path}: {text}" for text in compare_command_entry(entry, ours[path])]
    return sorted(found)


def compare_command_entry(classic, ours):
    """Yield the differences of a command, an option or an argument.

    The name of its parameter matters too: CELERY_BEAT_MAX_INTERVAL sets max_interval.
    """
    if classic[0] != ours[0]:
        yield f"{classic[0]} -> {ours[0]}"
        return
    flags = 1
    if classic[0] in {"option", "argument"}:
        flags = 2
        if classic[1] != ours[1]:
            yield f"parameter name {classic[1]} -> {ours[1]}"
    old, new = (dict(text.partition("=")[::2] for text in entry[flags:]) for entry in (classic, ours))
    for key in sorted({*old, *new}):
        if key.startswith("-"):
            if key not in new:
                yield f"{key} {GONE}"
        elif old.get(key) != new.get(key):
            yield f"{key} {flag_text(old, key)} -> {flag_text(new, key)}"


def flag_text(flags, key):
    return "no" if key not in flags else flags[key] or "yes"


def compare_outcomes(title, classic, ours):
    """Return the differences ``title [case] key: text`` of one behaviour row.

    What is the same in every case is reported once, as ``title [every case]``.
    """
    per_case = {case: set(compare_plain(classic[case], ours.get(case, "missing"))) for case in classic}
    everywhere = set.intersection(*per_case.values()) if len(per_case) > 1 else set()
    found = [f"{title} [every case]{text}" for text in everywhere]
    found += [f"{title} [{case}]{text}" for case, texts in per_case.items() for text in texts - everywhere]
    found += [f"{title} [{case}]: not recorded yet, run tests/compat/record.py" for case in ours.keys() - classic]
    return sorted(found)


def compare_plain(classic, ours, path=""):
    """Yield ``path: text`` for plain data; only dicts are looked into."""
    if isinstance(classic, dict) and isinstance(ours, dict):
        for key in classic.keys() | ours.keys():
            if key not in classic:
                yield f"{path} {key}: new, {ours[key]}"
            elif key not in ours:
                yield f"{path} {key}: {GONE}"
            else:
                yield from compare_plain(classic[key], ours[key], f"{path} {key}")
    elif classic != ours:
        yield f"{path}: {' -> '.join(texts_of(classic, ours))}"


def texts_of(*values):
    """Return the values as text, quoted if they would be empty or look the same without."""
    texts = [str(value) for value in values]
    return texts if all(texts) and texts[0] != texts[1] else [repr(value) for value in values]
