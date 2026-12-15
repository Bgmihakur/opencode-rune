class LegacyStages:
    _stages = {}

    @classmethod
    def register(cls, name, fn):
        cls._stages[name] = fn
