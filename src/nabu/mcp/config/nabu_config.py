"""Nabu MCP configuration dataclasses."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, List, Dict, Set

import yaml

from nabu.mcp.config.codebase_config import CodebaseConfig


def _load_yaml(yaml_path: Path) -> dict:
    """Load a YAML file as a plain dict."""
    with open(yaml_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@dataclass
class MCPContext:
    """
    Context configuration for an MCP server.

    Defines which tools are enabled/disabled and stores tool-specific
    config overrides. Extra fields from the YAML are kept on `_extra_config`
    for subclass access.
    """

    name: str = "default"
    description: str = ""
    enabled_tools: Set[str] = field(default_factory=set)
    disabled_tools: Set[str] = field(default_factory=set)
    tool_config_overrides: dict = field(default_factory=dict)

    @classmethod
    def from_yaml(cls, yaml_path: Path) -> "MCPContext":
        data = _load_yaml(yaml_path)

        name = data.pop("name", yaml_path.stem)
        description = data.pop("description", "")
        enabled_tools = set(data.pop("enabled_tools", []) or [])
        disabled_tools = set(data.pop("disabled_tools", []) or [])
        tool_config_overrides = data.pop("tool_config_overrides", {}) or {}

        instance = cls(
            name=name,
            description=description,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
            tool_config_overrides=tool_config_overrides,
        )
        # Remaining keys (e.g. watch_enabled, extra_ignore_patterns) flow here.
        instance._extra_config = data
        return instance

    @classmethod
    def load(
        cls,
        context_name_or_path: str,
        contexts_dir: Optional[Path] = None,
    ) -> "MCPContext":
        if context_name_or_path.endswith((".yml", ".yaml")):
            return cls.from_yaml(Path(context_name_or_path))

        if contexts_dir is None:
            contexts_dir = Path(__file__).parent / "contexts"

        context_file = contexts_dir / f"{context_name_or_path}.yml"
        if not context_file.exists():
            raise FileNotFoundError(
                f"Context '{context_name_or_path}' not found at {context_file}"
            )
        return cls.from_yaml(context_file)

    @classmethod
    def load_default(cls, contexts_dir: Optional[Path] = None) -> "MCPContext":
        return cls.load("default", contexts_dir=contexts_dir)


@dataclass
class MCPConfig:
    """Base MCP server configuration."""

    server_name: str = "mcp_server"
    dev_mode: bool = False
    log_level: str = "INFO"
    context: MCPContext = field(default_factory=MCPContext)


@dataclass
class NabuContext(MCPContext):
    """Nabu-specific context configuration."""
    pass


@dataclass
class NabuConfig(MCPConfig):
    """Nabu MCP server configuration."""

    # Multiple codebase support
    codebases: Dict[str, CodebaseConfig] = field(default_factory=dict)
    active_codebase: Optional[str] = None

    # FTS defaults
    fts_default_top: int = 25
    fts_default_context_lines: int = 3
    fts_default_max_snippets: int = 5

    # File watcher (global defaults — per-codebase overrides live on CodebaseConfig)
    watch_debounce_seconds: float = 5.0
    extra_ignore_patterns: Optional[List[str]] = None
    watch_extensions: Optional[List[str]] = None

    server_name: str = "nabu_mcp"
    context: NabuContext = field(default_factory=lambda: NabuContext.load_default(
        contexts_dir=Path(__file__).parent / "contexts"
    ))

    @classmethod
    def from_args(cls, args) -> "NabuConfig":
        """Build config from argparse Namespace."""
        contexts_dir = Path(__file__).parent / "contexts"

        if getattr(args, "context", None):
            context = NabuContext.load(args.context, contexts_dir=contexts_dir)
        else:
            context = NabuContext.load_default(contexts_dir=contexts_dir)

        extra_config = getattr(context, "_extra_config", {}) or {}

        codebases: Dict[str, CodebaseConfig] = {}
        active_codebase: Optional[str] = None

        if getattr(args, "codebase", None):
            for i, codebase_spec in enumerate(args.codebase):
                try:
                    cb_config = CodebaseConfig.from_string(codebase_spec)
                except ValueError as e:
                    raise ValueError(f"Invalid codebase specification: {e}")
                codebases[cb_config.name] = cb_config
                if i == 0:
                    active_codebase = cb_config.name

            if getattr(args, "active", None):
                if args.active not in codebases:
                    raise ValueError(
                        f"Active codebase '{args.active}' not found in registered codebases"
                    )
                active_codebase = args.active

        elif getattr(args, "db_path", None) and getattr(args, "repo_path", None):
            # Legacy single-codebase mode
            cb_config = CodebaseConfig(
                name="default",
                repo_path=Path(args.repo_path),
                db_path=Path(args.db_path),
                role="active",
                watch_enabled=extra_config.get("watch_enabled", False),
            )
            codebases["default"] = cb_config
            active_codebase = "default"

        return cls(
            codebases=codebases,
            active_codebase=active_codebase,
            dev_mode=getattr(args, "dev_mode", False),
            log_level=getattr(args, "log_level", "INFO"),
            context=context,
            watch_debounce_seconds=extra_config.get("watch_debounce_seconds", 5.0),
            extra_ignore_patterns=extra_config.get("extra_ignore_patterns"),
            watch_extensions=extra_config.get("watch_extensions"),
        )

    def get_active_codebase_config(self) -> Optional[CodebaseConfig]:
        if self.active_codebase and self.active_codebase in self.codebases:
            return self.codebases[self.active_codebase]
        return None
