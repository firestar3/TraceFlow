"""Classify a script's SystemExit without calling the exit object's methods."""


def successful_exit(exc):
    code = exc.code
    return code is None or (issubclass(type(code), int) and int.__eq__(code, 0))
