import subprocess
import sys


def test_register_after_fork_runs_in_a_child_of_multiprocessing():
    code = """
import multiprocessing
from kombu.utils.compat import register_after_fork

class Resource:
    pid = "of the parent"

resource = Resource()
register_after_fork(resource, lambda resource: setattr(resource, "pid", "reset"))
context = multiprocessing.get_context("fork")
answers = context.SimpleQueue()
child = context.Process(target=lambda: answers.put(resource.pid))
child.start()
child.join()
print(answers.get(), "/", resource.pid)
"""
    result = subprocess.run([sys.executable, "-c", code], check=True, timeout=60, capture_output=True, text=True)
    assert result.stdout == "reset / of the parent\n"
