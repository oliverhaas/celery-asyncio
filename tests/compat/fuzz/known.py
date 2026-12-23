"""Causes of differences that are not bugs of this package. See docs/development/compatibility.md.

Each function gets the case, the path to the part that differs, and that part on both sides (``None`` where one side has
nothing), and returns whether its cause explains the difference. The more it looks at, the less it can hide.
"""

KNOWN = {}


def known(area, cause):
    """Register a function for an area. The report counts the differences of each cause."""
    return lambda explains: KNOWN.setdefault(area, {}).setdefault(cause, explains)


def anywhere(data, wanted):
    """Whether a random program contains a value for which ``wanted`` is true."""
    items = data.values() if isinstance(data, dict) else data if isinstance(data, (list, tuple)) else ()
    return wanted(data) or any(anywhere(item, wanted) for item in items)


@known("messages", "task_default_priority is also for send_task()")
def _(case, path, classic, ours):
    default = case["settings"].get("task_default_priority")
    return path[-1:] == ("priority",) and case["how"].startswith("send_task") and classic is None and ours == default


@known("messages", "a broker without exchanges is told the type of the one that a task goes to")
def _(case, path, classic, ours):
    return path[-1:] == ("declare",) and [item for item in ours if len(item) != 2] == classic


@known("messages", "classic loses a task for a queue without an exchange when the exchange type is not direct")
def _(case, path, classic, ours):
    def sent_to(data):
        return (
            isinstance(data, tuple) and data[:1] == ("Queue",) and "exchange" not in data[2] and ours in ("", data[1])
        )

    return path[-1:] in {("exchange",), ("routing_key",)} and anywhere(case, sent_to)


@known("canvas", "classic turns the tasks of a group inside of a group around")
def _(case, path, classic, ours):
    def turned(data):
        members = data[1] if isinstance(data, tuple) and data[0] in ("group", "chord") else ()
        return any(member[0] == "group" and len(member[1]) > 1 for member in members)

    return path != () and anywhere(case, turned)


@known("canvas", "classic drops the arguments for a chain that starts with a group")
def _(case, path, classic, ours):
    def starts_with_group(data):
        return isinstance(data, tuple) and data[0] == "chain" and data[1][0][0] == "group"

    return path != () and bool(case["args"]) and anywhere(case, starts_with_group)


@known("canvas", "classic drops the options that were set on a group when it becomes a chord")
def _(case, path, classic, ours):
    names = [step[0] for step in case["steps"]]
    joined = "set" in names and "|" in names[names.index("set") :]
    return path != () and joined and case["canvas"][0] == "group"


@known("canvas", "a group takes a link_error")
def _(case, path, classic, ours):
    return path == () and "Cannot add link to group" in str(classic)


@known("canvas", "classic loses the app of a signature from JSON")
def _(case, path, classic, ours):
    return path in {(), ("raises",)} and "NotRegistered" in str(classic) and ("json",) in case["steps"]


@known("canvas", "a chord sends its size along for backends that count")
def _(case, path, classic, ours):
    return path[-1:] == ("chord_size",) and classic is None


@known("canvas", "an errback of a nested chord runs once, for the outer body")
def _(case, path, classic, ours):
    return path[-1:] == ("link_error",) and isinstance(classic, list) and len(classic) > len(ours or ())


def canvas_of(case):
    """Return the canvas of a case with what its steps join to it."""
    return ("chain", [case["canvas"], *(step[1] for step in case["steps"] if step[0] == "|")])


def ends_in_group(data):
    match data:
        case ("chain", items):
            return ends_in_group(items[-1])
        case ("chord", _, body):
            return ends_in_group(body)
    return data[0] == "group"


def has_step_after_chord_with_group(data):
    """Whether a step follows a chord that ends in a group. A group after a group is such a chord."""
    if data[0] not in {"chain", "group", "chord"}:
        return False
    after_group = after_chord = False
    for item in data[1] if data[0] == "chain" else ():
        if after_chord:
            return True
        after_chord = ends_in_group(item) and (after_group or item[0] != "group")
        after_group = ends_in_group(item)
    return any(map(has_step_after_chord_with_group, [*data[1], *data[2:]]))


def both_have_ids(classic, ours):
    return "<id " in str(classic) and "<id " in str(ours)


@known("canvas", "a step after a chord that ends in a group runs once")
def _(case, path, classic, ours):
    return path != () and has_step_after_chord_with_group(canvas_of(case))


@known("canvas", "only the last task of an eager chain has the id of the chain")
def _(case, path, classic, ours):
    def chained(data):
        return isinstance(data, tuple) and data[:1] == ("chain",) and len(data[1]) > 1

    eager = case["how"] == "run eagerly" and anywhere(canvas_of(case), chained)
    return eager and (path == ("stored",) or both_have_ids(classic, ours))


@known("canvas", "classic sends the inner parts of a canvas from JSON through the current app")
def _(case, path, classic, ours):
    lost = classic == "queue of another app" or (classic is None and path[-1:] == ("ignore_result",))
    return ("json",) in case["steps"] and (lost or both_have_ids(classic, ours))


@known("canvas", "the result of an inner group has the ids of its tasks, in classic those of no task")
def _(case, path, classic, ours):
    def waits_for_group(data):
        match data:
            case ("chord", *_):
                return True
            case ("chain", [*items, _]):
                return any(item[0] == "group" for item in items)
        return False

    _, parts = canvas_of(case)
    inner = parts if len(parts) > 1 else parts[0][1:]
    new = classic is None and path[-1:] == ("task_id",)
    return case["how"] == "send" and anywhere(inner, waits_for_group) and (new or both_have_ids(classic, ours))
