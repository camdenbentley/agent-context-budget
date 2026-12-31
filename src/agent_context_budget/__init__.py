"""Measure the context a repository and user setup add before an AI coding agent's first prompt."""
__version__ = "0.2.0"


def scan(*args, **kwargs):
    """Analyze a repository and return a JSON-serializable report."""
    from .core import scan as _scan
    return _scan(*args, **kwargs)


__all__ = ["scan", "__version__"]
