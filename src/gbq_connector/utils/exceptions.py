
class NoSchemaError(Exception):
    pass


class CloudFileNotFoundError(Exception):
    pass


class PromotionError(Exception):
    """Raised when a load fails validation and is not published."""
    pass


class PruneError(Exception):
    """Raised when old loads cannot be pruned safely; nothing was deleted."""
    pass
