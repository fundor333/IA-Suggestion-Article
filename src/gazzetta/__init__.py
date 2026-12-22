"""Gazzetta: daily reading picks from your FreshRSS, ranked locally.

The package fetches new items from a FreshRSS instance, a collection of feeds, or both, learns what the owner
likes from the links they saved and the posts they wrote, and delivers a short
daily selection to several channels (Markdown, static web page and Atom feed,
a FreshRSS label and Telegram).
"""

import warnings
from importlib.metadata import PackageNotFoundError, version

# trafilatura probes urllib3's optional SOCKS support at import time; gazzetta never uses it.
warnings.filterwarnings("ignore", message="SOCKS support in urllib3 requires", module="urllib3")

try:
    __version__ = version("gazzetta")
except PackageNotFoundError:  # pragma: no cover - only when running from a raw checkout
    __version__ = "0.0.0"

__all__ = ["__version__"]
