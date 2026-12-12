"""Redefined function: only the last def counts at runtime."""


def dup(x):
    return x + 1


def dup(x):
    return x + 2
