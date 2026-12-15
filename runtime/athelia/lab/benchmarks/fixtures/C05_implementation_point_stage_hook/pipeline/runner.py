from pipeline.stages import StageRegistry, register_builtin_stages

register_builtin_stages()


def run(stage_name, payload):
    fn = StageRegistry.get(stage_name)
    return fn(payload)
