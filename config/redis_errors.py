from redis._parsers.base import BaseParser
from redis.exceptions import ConnectionError


class NoReplicasError(ConnectionError):
    """Redis master rejected a write because it has no in-sync replicas."""


BaseParser.EXCEPTION_CLASSES["NOREPLICAS"] = NoReplicasError
