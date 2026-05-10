"""Job source modules. Each exposes a `fetch(config) -> list[Job]` function."""
from . import greenhouse, lever, ashby, ycombinator, custom_pages, indeed, linkedin

__all__ = ["greenhouse", "lever", "ashby", "ycombinator", "custom_pages", "indeed", "linkedin"]
