import time

import numpy as np

provides = [
    "add",
    "abortable_sequence",
    "exceptional_add",
    "array_test",
    "sine_test",
    "log_test"
]


def add(a=0, b=0):
    """Add two numbers slowly, printing progress as it goes.

    The sequence loops 10 times with a 0.5 second delay per loop, so it takes about 5 seconds to
    complete. This makes it useful for observing log output from a running sequence.

    :param a: first number to add
    :param b: second number to add
    :return: the sum of a and b
    """
    print("Adding {} and {}".format(a, b))
    for i in range(10):
        time.sleep(0.5)
        print("Add sequence loop count {}".format(i))

    print("Done adding, result is {}".format(a + b))
    return a + b


def exceptional_add(a=0, b=0):
    """Add two numbers immediately, raising an exception if the sum is 42.

    This sequence demonstrates how an exception raised in a sequence is reported back to the
    caller as an error. Inspired by Douglas Adams' "The Hitchhiker's Guide to the Galaxy", where 42
    is the answer to the ultimate question of life, the universe, and everything.

    :param a: first number to add
    :param b: second number to add
    :return: the sum of a and b
    :raises ValueError: if the sum of a and b is 42
    """
    sum = a + b
    print("Adding {} and {}".format(a, b))
    if sum == 42:
        raise ValueError(
            "The answer to the ultimate question of life, the universe, and everything is not allowed here."
        )

    return a + b


def abortable_sequence(num_loops=100, loop_delay=0.1):
    """Run a long loop that reports progress and can be aborted.

    The sequence runs for approximately num_loops * loop_delay seconds (10 seconds with the
    defaults), updating the sequencer progress on each loop and printing a message every 10
    loops. It checks for an abort request on each loop and stops early if one is received.

    :param num_loops: number of loops to run
    :param loop_delay: delay in seconds between loops
    :return: the index of the last loop completed
    """
    set_progress(0, num_loops)

    for i in range(num_loops):
        if i % 10 == 0:
            print("Loop count {}".format(i))

        time.sleep(loop_delay)
        set_progress(i + 1, num_loops)
        if abort_sequence():
            print("Aborting sequence")
            break

    print("Sequence complete")
    return i


def array_test(shape=[10, 10]):
    """Create a numpy array of sequential integers with the specified shape.

    This sequence demonstrates returning a numpy array to the caller.

    :param shape: list of dimensions of the array to create
    :return: numpy array containing 0 to N-1, where N is the product of the dimensions
    """
    arr = np.arange(np.prod(shape)).reshape(shape)
    print("Numpy array created with shape", shape)
    return arr


def sine_test(freq=5, duration=1, rate=1000):
    """Generate a sampled sine wave.

    This sequence demonstrates returning multiple numpy arrays to the caller as a tuple.

    :param freq: frequency of the sine wave in Hz
    :param duration: duration of the signal in seconds
    :param rate: sample rate in samples per second
    :return: tuple of (time, signal) numpy arrays, each with duration * rate samples
    """
    t = np.linspace(0, duration, int(rate * duration), endpoint=False)
    signal = np.sin(2 * np.pi * freq * t)
    print(f"Sine wave generated with frequency: {freq}")
    return t, signal

def log_test(time_a=5, time_b=7):
    """Emit print and log messages using various string formatting styles.

    This sequence demonstrates how print output and log messages at debug, info, warning and
    error levels are relayed from a sequence to the caller. The parameters are only used as
    values to include in the messages.

    :param time_a: first value to include in messages
    :param time_b: second value to include in messages
    :return: None
    """
    print("print (traditional formatting) args were time_a %s, time_b %s" % (time_a, time_b))
    log.debug("log (traditional formatting) args were time_a %s, time_b %s" % (time_a, time_b))

    print("print (string.format) args were time_a {}, time_b {}".format(time_a, time_b))
    log.info("log (string.format) args were time_a {}, time_b {}".format(time_a, time_b))

    print(f"print (f-string) args were time_a {time_a}, time_b {time_b}")
    log.warning(f"log (f-string) args were time_a {time_a}, time_b {time_b}")

    print("print (arg list) args were:", time_a, time_b)
    log.error("log (arg list) args were: %s %s", time_a, time_b)
    log.error("log (arg list, no formatting) args were:", time_a, time_b)

