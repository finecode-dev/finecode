"""Leading comments and decorators."""

value = 41


# module-level note about the helper below


def helper(x):
    # inner comment describing the computation
    result = x * 2 + 1
    return result

    # stray deep comment: belongs to the block above, not to after_stray


def after_stray(y):
    return y + 1
