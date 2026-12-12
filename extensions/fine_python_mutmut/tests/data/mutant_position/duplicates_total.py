"""Duplicate identical lines inside one function."""


def total(xs):
    acc = 0
    acc = acc + 1
    for v in xs:
        acc = acc + v
    acc = acc + 1
    return acc
