"""FORGE — Framework for Optimized Resource-Constrained Generative Execution."""
__version__ = "0.1.0rc1"

from .contracts import CONTRACT_VERSION  # noqa: E402

__all__ = ["__version__", "CONTRACT_VERSION"]


def __getattr__(name):  # lazy facade so `import forge` stays cheap and stdlib-only
    if name in ("Forge", "open_forge"):
        from . import api
        return getattr(api, name)
    raise AttributeError(name)
