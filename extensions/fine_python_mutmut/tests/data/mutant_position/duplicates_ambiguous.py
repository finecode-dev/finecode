"""Duplicate identical lines with an ambiguous fallback."""


def total(xs):
    acc = 0
    acc = acc + 2
    for v in xs:
        acc = acc + v
    acc = acc + 1
    acc = acc + 1
    return acc
