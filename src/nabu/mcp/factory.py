"""Nabu MCP factory: builds and runs a FastMCP server."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Iterator, List, Set, Optional
import asyncio
import inspect
import logging
import re
import time

from mcp.server.fastmcp import FastMCP
from typing_extensions import Annotated
from pydantic import Field

from nabu.mcp.config.nabu_config import NabuConfig
from nabu.mcp.markers import ToolMarkerDevOnly, ToolMarkerOptional
from nabu.mcp.tools.base import NabuTool

logger = logging.getLogger(__name__)


_JSON_TO_PY = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


class NabuMCPFactory:
    """
    Builds a FastMCP server for nabu.

    Owns:
    - Configuration
    - NabuAgent (stateful resources: db managers, updaters, file watchers)
    - Tool discovery and registration
    - Server lifecycle (startup/shutdown)
    """

    def __init__(self, config: NabuConfig):
        self.config = config

        # Logging setup
        log_level = getattr(logging, config.log_level.upper(), logging.INFO)
        logging.basicConfig(level=log_level)
        if config.dev_mode:
            logger.setLevel(logging.DEBUG)
            logger.info("Running in DEVELOPMENT MODE")

        # Stateful resources
        from nabu.mcp.agent import NabuAgent
        self.agent = NabuAgent(config, factory=self)

        # Tool instances (lazy)
        self._tool_instances: Optional[List[NabuTool]] = None

    # ---------------------------------------------------------------------
    # Agent attribute passthrough
    # Tools historically reached resources via `self.factory.*`. Keep the
    # surface so tools don't need to change.
    # ---------------------------------------------------------------------

    @property
    def db_managers(self):
        return self.agent.db_managers

    @property
    def incremental_updaters(self):
        return self.agent.incremental_updaters

    @property
    def db_manager(self):
        return self.agent.db_manager

    @db_manager.setter
    def db_manager(self, value):
        self.agent.db_manager = value

    @property
    def incremental_updater(self):
        return self.agent.incremental_updater

    @incremental_updater.setter
    def incremental_updater(self, value):
        self.agent.incremental_updater = value

    @property
    def auto_indexer(self):
        return self.agent.auto_indexer

    @auto_indexer.setter
    def auto_indexer(self, value):
        self.agent.auto_indexer = value

    # ---------------------------------------------------------------------
    # Tool discovery / instantiation
    # ---------------------------------------------------------------------

    def _discover_tool_classes(self) -> List[type]:
        """
        Discover all NabuTool subclasses exported from nabu.mcp.tools.
        """
        import nabu.mcp.tools as tools_pkg

        discovered: List[type] = []
        seen = set()
        for name in getattr(tools_pkg, "__all__", []):
            cls = getattr(tools_pkg, name, None)
            if (
                isinstance(cls, type)
                and issubclass(cls, NabuTool)
                and cls is not NabuTool
                and cls not in seen
            ):
                discovered.append(cls)
                seen.add(cls)
        return discovered

    def _filter_enabled_tools(self, tool_classes: List[type]) -> List[type]:
        """
        Apply context's enabled/disabled lists and marker-based gating.
        """
        enabled = self.config.context.enabled_tools
        disabled = self.config.context.disabled_tools
        dev_mode = self.config.dev_mode

        result: List[type] = []
        for cls in tool_classes:
            name = cls.get_name()

            if name in disabled:
                continue
            if enabled and name not in enabled:
                # When enabled is set, it's exclusive.
                # Empty set means "all defaults allowed".
                continue
            if issubclass(cls, ToolMarkerDevOnly) and not dev_mode:
                continue
            if issubclass(cls, ToolMarkerOptional) and (not enabled or name not in enabled):
                # Optional tools require explicit opt-in.
                continue

            result.append(cls)
        return result

    def _iter_tools(self) -> Iterator[NabuTool]:
        if self._tool_instances is None:
            tool_classes = self._filter_enabled_tools(self._discover_tool_classes())
            instances: List[NabuTool] = []
            for cls in tool_classes:
                try:
                    instances.append(cls(factory=self))
                except Exception as e:
                    logger.error(f"Failed to instantiate tool {cls.__name__}: {e}", exc_info=True)
            self._tool_instances = instances
            logger.info(
                f"Instantiated {len(instances)} tools: "
                f"{[c.get_name() for c in tool_classes]}"
            )
        return iter(self._tool_instances)

    # ---------------------------------------------------------------------
    # FastMCP tool registration (typed-wrapper pattern)
    # ---------------------------------------------------------------------

    def _build_typed_wrapper(self, tool: NabuTool):
        """
        Generate an async function with explicit parameter annotations matching
        the tool's schema. FastMCP introspects these annotations to expose
        proper parameter info to MCP clients.
        """
        schema = tool.get_tool_schema()
        params_schema = schema.get("parameters", {})
        properties = params_schema.get("properties", {})
        required = set(params_schema.get("required", []))

        annotations: dict = {}
        param_defs: List[str] = []

        for param_name, param_info in properties.items():
            python_type = _JSON_TO_PY.get(param_info.get("type", "string"), str)
            param_desc = param_info.get("description", "")
            default_value = param_info.get("default", inspect.Parameter.empty)

            annotations[param_name] = (
                Annotated[python_type, Field(description=param_desc)]
                if param_desc else python_type
            )

            if param_name in required:
                param_defs.append(param_name)
            elif default_value == inspect.Parameter.empty:
                param_defs.append(f"{param_name}=None")
            else:
                param_defs.append(f"{param_name}={default_value!r}")

        param_list = ", ".join(param_defs)
        kwargs_build = "{" + ", ".join(f"'{p}': {p}" for p in properties) + "}"

        func_code = f"""
async def typed_wrapper({param_list}):
    from dataclasses import asdict
    kwargs = {kwargs_build}
    response = await tool_instance.execute_tool(**kwargs)
    return asdict(response) if not isinstance(response, dict) else response
"""
        namespace = {"tool_instance": tool}
        exec(func_code, namespace)
        wrapper = namespace["typed_wrapper"]
        wrapper.__annotations__ = annotations
        return wrapper

    def _register_tools(self, mcp: FastMCP) -> None:
        count = 0
        for tool in self._iter_tools():
            schema = tool.get_tool_schema()
            wrapper = self._build_typed_wrapper(tool)
            mcp.tool(name=tool.get_name(), description=schema.get("description", ""))(wrapper)
            count += 1
        logger.info(f"Registered {count} tools with MCP server")

    # ---------------------------------------------------------------------
    # Initial instructions (template rendering)
    # ---------------------------------------------------------------------

    def _get_initial_instructions(self) -> str:
        """
        Render the instructions template.

        Template supports:
        - Read(@./path)              -> inline file content
        - Read(@./path:dev-mode)     -> only when dev_mode is True
        - Read(@./path:!dev-mode)    -> only when dev_mode is False
        """
        template_path = Path(__file__).parent / "resources" / "instructions_template.md"
        if not template_path.exists():
            logger.warning(f"Instructions template not found: {template_path}")
            return ""

        try:
            text = template_path.read_text(encoding="utf-8")
            text = self._render_read_directives(text, template_path.parent)
            return text
        except Exception as e:
            logger.error(f"Failed to render instructions: {e}", exc_info=True)
            return ""

    _READ_RE = re.compile(r"Read\(@(?P<path>[^):]+)(?::(?P<cond>!?[\w-]+))?\)")

    def _render_read_directives(self, text: str, base_dir: Path) -> str:
        dev_mode = self.config.dev_mode

        def replace(match: re.Match) -> str:
            rel_path = match.group("path").strip()
            cond = match.group("cond")

            if cond:
                negate = cond.startswith("!")
                key = cond.lstrip("!")
                if key == "dev-mode":
                    enabled = dev_mode if not negate else not dev_mode
                else:
                    logger.warning(f"Unknown template condition: {cond}")
                    enabled = False
                if not enabled:
                    return ""

            target = (base_dir / rel_path).resolve()
            try:
                return target.read_text(encoding="utf-8")
            except FileNotFoundError:
                logger.warning(f"Template include not found: {target}")
                return ""

        return self._READ_RE.sub(replace, text)

    # ---------------------------------------------------------------------
    # Lifecycle
    # ---------------------------------------------------------------------

    @asynccontextmanager
    async def server_lifespan(self, mcp_server: FastMCP) -> AsyncIterator[None]:
        logger.info("=" * 60)
        logger.info("Nabu MCP Server - Lifecycle Starting")
        logger.info("=" * 60)

        await self.agent.initialize()
        self._register_tools(mcp_server)

        logger.info("Nabu MCP Server - Ready")
        logger.info("=" * 60)

        try:
            yield
        finally:
            logger.info("=" * 60)
            logger.info("Nabu MCP Server - Shutdown")
            logger.info("=" * 60)
            await self.agent.shutdown()
            logger.info("Nabu MCP Server - Shutdown Complete")

    def create_mcp_server(self, host: str = "0.0.0.0", port: int = 8000) -> FastMCP:
        instructions = self._get_initial_instructions()
        return FastMCP(
            name=self.config.server_name,
            lifespan=self.server_lifespan,
            host=host,
            port=port,
            instructions=instructions,
        )

    # ---------------------------------------------------------------------
    # File-watcher callbacks (called from NabuAgent's FileWatcher threads)
    # ---------------------------------------------------------------------

    def _handle_file_change(self, file_path: str, codebase_name: str) -> None:
        updater = self.incremental_updaters.get(codebase_name)
        if not updater:
            logger.warning(
                f"File change detected but no updater for '{codebase_name}': {file_path}"
            )
            return

        try:
            logger.debug(f"Processing file change in '{codebase_name}': {file_path}")
            result = updater.update_file(file_path)
            if result.success:
                logger.info(
                    f"Auto-updated {Path(file_path).name} in '{codebase_name}': "
                    f"+{result.frames_added} -{result.frames_deleted} "
                    f"(={result.frames_stable}, {result.stability_percentage:.1f}% stable)"
                )
            else:
                logger.warning(
                    f"Failed to auto-update {file_path} in '{codebase_name}': {result.errors}"
                )
        except Exception as e:
            logger.error(
                f"Error handling file change for {file_path} in '{codebase_name}': {e}",
                exc_info=self.config.dev_mode,
            )

    def _handle_batch_start(self, file_paths: Set[str], codebase_name: str) -> None:
        from nabu.mcp.indexing import IndexingState, IndexingStatus

        logger.info(f"Batch start for '{codebase_name}': {len(file_paths)} file(s)")

        if self.auto_indexer:
            self.auto_indexer.status[codebase_name] = IndexingStatus(
                codebase=codebase_name,
                state=IndexingState.UPDATING,
                started_at=time.time(),
            )
            logger.info(f"Set '{codebase_name}' status to UPDATING")

        db_manager = self.db_managers.get(codebase_name)
        if not db_manager:
            return

        try:
            with db_manager.connection(load_extensions=True, mode="write") as conn:
                logger.info(f"Dropping FTS 'frame_fts_index' for '{codebase_name}'")
                conn.execute("CALL DROP_FTS_INDEX('Frame', 'frame_fts_index');")
                logger.info(f"Dropping FTS 'frame_resolution_fts_index' for '{codebase_name}'")
                conn.execute("CALL DROP_FTS_INDEX('Frame', 'frame_resolution_fts_index');")
                logger.info(f"Dropping vector index for '{codebase_name}'")
                conn.execute(
                    "CALL DROP_VECTOR_INDEX('Frame', 'frame_embedding_non_linear_consensus_idx');"
                )
            logger.info(f"Dropped all indexes for '{codebase_name}'")
        except Exception as e:
            logger.warning(f"Failed to drop indexes for '{codebase_name}': {e}")

        try:
            db_manager.flush_and_reopen()
            logger.info(f"Database flushed after index drops for '{codebase_name}'")
        except Exception as e:
            logger.error(
                f"Failed to flush database for '{codebase_name}': {e}", exc_info=True
            )

    def _handle_batch_end(
        self,
        file_paths: Set[str],
        success_count: int,
        error_count: int,
        codebase_name: str,
    ) -> None:
        from nabu.mcp.indexing import IndexingState, IndexingStatus

        logger.info(
            f"Batch end for '{codebase_name}': {success_count} succeeded, {error_count} failed"
        )

        db_manager = self.db_managers.get(codebase_name)
        if db_manager:
            try:
                asyncio.run(self._generate_embeddings_for_batch(file_paths, codebase_name))
            except Exception as e:
                logger.error(
                    f"Failed to generate embeddings for '{codebase_name}': {e}",
                    exc_info=True,
                )

            try:
                with db_manager.connection(load_extensions=True, mode="write") as conn:
                    logger.info(f"Creating FTS 'frame_fts_index' for '{codebase_name}'")
                    conn.execute(
                        """
                        CALL CREATE_FTS_INDEX(
                            'Frame',
                            'frame_fts_index',
                            ['type', 'language', 'confidence_tier', 'content'],
                            stemmer := 'porter'
                        );
                        """
                    )
                    logger.info(
                        f"Creating FTS 'frame_resolution_fts_index' for '{codebase_name}'"
                    )
                    conn.execute(
                        """
                        CALL CREATE_FTS_INDEX(
                            'Frame',
                            'frame_resolution_fts_index',
                            ['name', 'qualified_name', 'file_path'],
                            stemmer := 'porter'
                        );
                        """
                    )
                    logger.info(f"Creating vector index for '{codebase_name}'")
                    conn.execute(
                        """
                        CALL CREATE_VECTOR_INDEX(
                            'Frame',
                            'frame_embedding_non_linear_consensus_idx',
                            'embedding_non_linear_consensus',
                            metric := 'cosine'
                        );
                        """
                    )
                logger.info(f"Recreated all indexes for '{codebase_name}'")
            except Exception as e:
                logger.error(
                    f"Failed to recreate indexes for '{codebase_name}': {e}",
                    exc_info=True,
                )

        if self.auto_indexer:
            self.auto_indexer.status[codebase_name] = IndexingStatus(
                codebase=codebase_name,
                state=IndexingState.INDEXED,
            )
            logger.info(f"Set '{codebase_name}' status to INDEXED")

    async def _generate_embeddings_for_batch(
        self, file_paths: Set[str], codebase_name: str
    ) -> None:
        from nabu.embeddings import (
            get_unixcoder_generator,
            get_codebert_generator,
        )
        from nabu.embeddings.base import compute_non_linear_consensus

        db_manager = self.db_managers.get(codebase_name)
        if not db_manager:
            logger.warning(
                f"No db_manager for '{codebase_name}' - skipping embedding generation"
            )
            return

        try:
            with db_manager.connection(load_extensions=True, mode="read") as conn:
                query = """
                    MATCH (f:Frame)
                    WHERE f.file_path IN $file_paths
                      AND f.type = 'CALLABLE'
                      AND f.embedding_non_linear_consensus IS NULL
                    RETURN f.id, f.content, f.qualified_name, f.name
                """
                result = conn.execute(query, {"file_paths": list(file_paths)})
                frames_to_embed = list(result)
        except Exception as e:
            logger.error(f"Failed to query frames for embedding: {e}")
            return

        if not frames_to_embed:
            logger.info(f"No CALLABLEs need embeddings in '{codebase_name}'")
            return

        logger.info(
            f"Generating embeddings for {len(frames_to_embed)} CALLABLEs in '{codebase_name}'"
        )

        try:
            ux_gen = get_unixcoder_generator()
            cb_gen = get_codebert_generator()
        except Exception as e:
            logger.error(f"Failed to load embedding generators: {e}")
            return

        from nabu.core.frames import AstCallableFrame
        from nabu.core.frame_types import FrameNodeType

        pseudo_frames = []
        for row in frames_to_embed:
            frame_id, content, qualified_name, name = row[0], row[1], row[2], row[3]
            pseudo_frames.append(AstCallableFrame(
                id=frame_id,
                type=FrameNodeType.CALLABLE,
                name=name or (qualified_name.split(".")[-1] if qualified_name else ""),
                qualified_name=qualified_name or "",
                content=content or "",
                confidence=1.0,
                file_path="",
                start_line=0,
                end_line=0,
            ))

        try:
            ux_embeddings, cb_embeddings = await asyncio.gather(
                ux_gen.generate_embeddings_batch(pseudo_frames, batch_size=8),
                cb_gen.generate_embeddings_batch(pseudo_frames, batch_size=8),
            )
        except Exception as e:
            logger.error(f"Embedding generation failed: {e}")
            return

        updated = 0
        try:
            with db_manager.connection(load_extensions=True, mode="write") as conn:
                for frame, ux_emb, cb_emb in zip(pseudo_frames, ux_embeddings, cb_embeddings):
                    if ux_emb and cb_emb:
                        try:
                            consensus = compute_non_linear_consensus(ux_emb, cb_emb)
                            conn.execute(
                                """
                                MATCH (f:Frame {id: $frame_id})
                                SET f.embedding_non_linear_consensus = $embedding
                                """,
                                {"frame_id": frame.id, "embedding": consensus},
                            )
                            updated += 1
                        except Exception as e:
                            logger.warning(
                                f"Failed to update embedding for {frame.id}: {e}"
                            )
        except Exception as e:
            logger.error(f"Database update during embedding generation failed: {e}")
            return

        logger.info(
            f"Updated embeddings for {updated}/{len(frames_to_embed)} CALLABLEs in '{codebase_name}'"
        )
