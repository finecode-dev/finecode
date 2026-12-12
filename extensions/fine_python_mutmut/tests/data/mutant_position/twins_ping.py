"""Same method name in two sibling classes."""


class Alpha:
    def ping(self, n):
        return n + 1


class Beta:
    def ping(self, n):
        return n + 2
