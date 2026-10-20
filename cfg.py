#!/usr/bin/env python3

import logging
import subprocess
import sys
from argparse import ArgumentParser, Namespace
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import ClassVar, Generic, TypeVar

logger = logging.getLogger(__name__)

# Shared across ConfigValue and the factory functions below. Using the old
# TypeVar + Generic style (rather than PEP 695's `class Foo[T]` / `def f[T]`)
# so this still works on Python versions before 3.12.
T = TypeVar("T")


class ConfigException(Exception):
    """Raised when configuration is invalid"""


def get_git_config_value(
    key: str,
    required: bool = False,
    default: str | None = None,
    config_file: Path | None = None,
) -> str | None:
    """Get a git configuration value for `key`.

    Returns `default` (which may be None) if the key is not set, or if git
    itself can't be read (e.g. not installed) -- that's treated as "this
    source has nothing to offer," not a fatal error, so later fallback
    tiers (system detection, CLI flags) still get a chance to supply it.

    Raises ConfigException only if `required` is True, no value is found,
    and no `default` was supplied -- i.e. this specific key has no fallback
    tier at all.
    """
    cmd = ["git", "config"]
    if config_file is not None:
        cmd += ["--file", str(config_file)]
    cmd += ["--get", key]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        logger.warning(
            "Could not read git config key '%s': the 'git' executable was not "
            "found on PATH. Install git (or add it to PATH) to use git config "
            "for this setting -- falling back to other configuration sources "
            "for now.",
            key,
        )
        return default

    value = result.stdout.strip()
    if not value:
        if required and default is None:
            raise ConfigException(
                f"Required git config key '{key}' is not set and has no "
                f"fallback. Fix this by running: git config --global {key} "
                "<value>"
            )
        return default

    return value


@dataclass
class ConfigValue(Generic[T]):
    """A single configuration value, tracking whether it was actually set
    (vs. left at an unset/default placeholder) and which git config key
    it is backed by, for use in error messages.
    """

    value: T
    is_set: bool = False
    config_key: str | None = None

    def set(self, value: T) -> None:
        """Explicitly assign a value and mark it as set.

        Use this instead of `self.value = x` for any post-construction
        mutation -- it makes "this is now a real, set value" an explicit
        action instead of something inferred from the assignment, which
        avoids depending on dataclass field-assignment order.
        """
        self.value = value
        self.is_set = True


def _from_git_config(
    key: str, fallback: T | None = None, convert: type = str
) -> ConfigValue[T]:
    """Wraps a default factory the ConfigValues inside Config can use to
    pull their value from git config, falling back to `fallback` if unset."""

    def factory() -> ConfigValue[T]:
        raw = get_git_config_value(key)
        if raw is None:
            return ConfigValue[T](value=fallback, is_set=False, config_key=key)

        if convert is bool:
            return ConfigValue[T](value=(raw == "true"), is_set=True, config_key=key)

        # assumes type to convert to has a good string -> type constructor...
        return ConfigValue[T](value=convert(raw), is_set=True, config_key=key)

    return field(default_factory=factory)


def _from_default_value(value: T | None) -> ConfigValue[T]:
    """Wraps a default factory the ConfigValues inside Config can use when
    there's no corresponding git config key -- just a static default."""

    def factory() -> ConfigValue[T]:
        return ConfigValue[T](value=value, is_set=value is not None, config_key=None)

    return field(default_factory=factory)


@dataclass
class Config:
    """Resolved configuration for the script, sourced from git config with
    static fallbacks, and overridable from the command line."""

    host: ConfigValue[str] = _from_git_config("my-script.host", fallback=None)
    path: ConfigValue[Path] = _from_git_config(
        "my-script.path", fallback=None, convert=Path
    )
    interactive: ConfigValue[bool] = _from_default_value(False)

    def __post_init__(self):
        """Attempt to fill in anything that wasn't set from git config."""

        if not self.host.is_set:
            try:
                self.host.set(self._try_to_resolve_host())
            except Exception as e:
                logger.warning(
                    "Could not auto-detect a host (%s). The script will keep "
                    "going, but you'll need to supply one yourself: run "
                    "`git config --global my-script.host <value>`, or pass "
                    "--hostname on the command line.",
                    e,
                )

        if not self.path.is_set:
            try:
                self.path.set(self._try_to_resolve_path())
            except Exception as e:
                logger.warning(
                    "Could not auto-detect a path (%s). The script will keep "
                    "going, but you'll need to supply one yourself: run "
                    "`git config --global my-script.path <value>`, or pass "
                    "--path on the command line.",
                    e,
                )

    def _try_to_resolve_host(self) -> str:
        logger.debug("Resolved host via system fallback.")
        return "zipline"

    def _try_to_resolve_path(self) -> Path:
        logger.debug("Resolved path via system fallback.")
        return Path.home()

    # Maps each field to the CLI flag that can supply it, for error messages.
    # ClassVar -- this is a shared lookup table, not a per-instance config
    # value, so it must stay out of the dataclass's own fields (a plain
    # annotated class attribute here would make @dataclass treat it as a
    # field, and dataclasses reject a mutable dict literal as a field
    # default: "ValueError: mutable default ... use default_factory").
    _CLI_FLAG_BY_FIELD: ClassVar[dict[str, str]] = {
        "host": "--hostname",
        "path": "--path",
        "interactive": "--interactive",
    }

    def validate(self):
        # Collect every missing field instead of raising on the first one,
        # so the person running the script can fix them all in one pass
        # instead of re-running the script once per missing value.
        problems = []
        for f in fields(self):
            value: ConfigValue = getattr(self, f.name)
            if not value.is_set:
                fixes = []
                if value.config_key:
                    fixes.append(
                        f"running `git config --global {value.config_key} <value>`"
                    )
                cli_flag = self._CLI_FLAG_BY_FIELD.get(f.name)
                if cli_flag:
                    fixes.append(f"passing `{cli_flag} <value>` on the command line")

                fix_text = " or ".join(fixes) if fixes else "providing a value for it"
                problems.append(f"  - '{f.name}': fix this by {fix_text}.")

        if problems:
            raise ConfigException(
                "Configuration is invalid -- the following value(s) are "
                "missing (not set in git config, and automatic detection "
                "either failed or isn't available for them):\n"
                + "\n".join(problems)
            )


def parse_arguments() -> Namespace:
    """Parse command-line arguments.

    NOTE: adding a new config option touches more than just this function.
    There's no single source of truth for a config field yet, so adding one
    means updating all of:
      1. This function -- register the flag with `parser.add_argument(...)`.
      2. `Config` -- add the `ConfigValue` field (via `_from_git_config` or
         `_from_default_value`), and a resolver in `__post_init__` if it
         should have a system fallback.
      3. `Config._CLI_FLAG_BY_FIELD` -- so `validate()`'s error message can
         point the user at the right flag.
      4. `main()` -- add the `if args.<x> is not None: config.<x>.set(...)`
         override line.
    Forgetting any one of these fails silently (e.g. a flag argparse accepts
    but that never reaches `Config`) rather than raising, so double check
    all four when adding a field.
    """
    parser = ArgumentParser(
        prog="test-config-reader",
        description="Test Reading Git Configuration",
    )

    parser.add_argument("-p", "--path", type=Path, help="path to config")
    parser.add_argument("-t", "--hostname", type=str, help="Hostname of system")
    parser.add_argument(
        "-i", "--interactive", action="store_true", help="auto-confirm prompts"
    )

    return parser.parse_args()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = parse_arguments()

    try:
        config = Config()

        # Only override values the user actually passed on the command line --
        # argparse leaves unset options as None (or False for store_true), and
        # blindly assigning those would wipe out whatever Config() already
        # resolved from git config / defaults.
        if args.hostname is not None:
            config.host.set(args.hostname)
        if args.path is not None:
            config.path.set(args.path)
        if args.interactive:
            config.interactive.set(True)

        # Validate after CLI overrides are applied, not before -- otherwise a
        # missing git config value could never be satisfied by a CLI flag.
        config.validate()
    except ConfigException as e:
        logger.error(str(e))
        return 1

    print("Hello World!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
