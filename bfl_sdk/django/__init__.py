"""Optional Django and DRF adapters for bfl-sdk.

Adapters are kept separate and lazily exported so plain Django projects do not
need DRF installed, and the core bfl_sdk modules never import Django or DRF.
"""

__all__ = ['capture_django_exception']


def __getattr__(name):
    if name == 'capture_django_exception':
        from .middleware import capture_django_exception

        return capture_django_exception
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
