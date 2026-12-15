class StageRegistry:
    _stages = {}

    @classmethod
    def register(cls, name, fn):
        cls._stages[name] = fn

    @classmethod
    def get(cls, name):
        return cls._stages[name]


def register_builtin_stages():
    StageRegistry.register("noop", lambda payload: payload)
