
class NoSchemaError(BaseException):
    pass


class CloudFileNotFoundError(Exception):
    pass


class PromotionError(Exception):
    """Raised when a load fails validation and is not published."""
    pass
