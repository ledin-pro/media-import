"""Faithful media and document imports into Markdown corpora."""

from importlib.metadata import PackageNotFoundError, version

from .config import Config, ConfigError, load_config

__all__ = ["Config", "ConfigError", "IMPORTER_VERSION", "load_config", "__version__"]

try:
    __version__ = version("pro-ledin-media-import")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0.4.0"

# Recorded in every manifest and generated frontmatter.
IMPORTER_VERSION = __version__
