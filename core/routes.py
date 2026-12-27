"""Model routes: the aliases clients can use as `model`."""


async def list_routes() -> list[dict]:
    """[{alias, strategy, targets: [{provider, model, weight}]}]"""
    return []
