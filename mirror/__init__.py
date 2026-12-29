import logging
from pathlib import Path

import mirror.plugin
import mirror.structure
import mirror.sync

conf: mirror.structure.Config
packages: mirror.structure.Packages
confPath: Path
publishPath: Path
log: logging.Logger = logging.getLogger("mirror")
worker: dict
status: dict
debug: bool = False
exit: bool = False
__version__ = "1.4.1"

STATE_PATH = Path("/var/lib/mirror/")
RUN_PATH = Path("/var/run/mirror/")


class ConfigurationError(ValueError):
    """A configuration field has an invalid value or JSON type."""


mirror.plugin.load_builtin_plugins()
