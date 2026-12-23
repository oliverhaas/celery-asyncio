"""Answer the questions of the driver with one of the two packages, whichever this Python can import."""

import os
import pickle
import signal
import sys
import warnings

import probes
from plain import attempt, numbered

import celery

SECONDS = 5


def answer(probe, *args):
    signal.alarm(SECONDS)
    try:
        return numbered(attempt(getattr(probes, probe), *args), {})
    except KeyboardInterrupt:
        return f"does not end within {SECONDS} seconds"
    finally:
        signal.alarm(0)


def main():
    # The answers go to the first stdout, and what the code under test prints goes to stderr.
    answers = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    signal.signal(signal.SIGALRM, signal.default_int_handler)  # Raises KeyboardInterrupt.
    warnings.simplefilter("ignore")
    reply = [probes.SERIES, celery.__version__]
    while True:
        pickle.dump(reply, answers)
        answers.flush()
        try:
            question = pickle.load(sys.stdin.buffer)
        except EOFError:
            return
        reply = answer(*question)


if __name__ == "__main__":
    main()
