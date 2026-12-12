"""Calculator with methods."""


class Calculator:
    def __init__(self, base):
        self.base = base

    def bump(self, delta):
        return self.base + delta

    async def abump(self, delta):
        return self.base + delta
