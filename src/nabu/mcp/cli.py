"""
Command-line interface for nabu MCP introspection and utilities.

Provides commands for discovering tools, inspecting schemas, and debugging.
"""

import click
import sys
import logging
import time
from pathlib import Path


def _print_error(message: str) -> None:
    click.echo(f"❌ Error: {message}", err=True)


def _validate_dir_or_exit(path: Path, error_message: str) -> None:
    if not path.exists() or not path.is_dir():
        _print_error(error_message)
        sys.exit(1)

@click.group()
@click.version_option()
def cli():
    """Nabu command-line interface"""
    pass

@cli.group()
def db():
    """Commands for database operations."""
    pass

@db.command("reindex")
@click.option(
    "--db-path",
    type=click.Path(),
    required=True,
    help="Path to KuzuDB database file"
)
@click.option(
    "--repo-path",
    type=click.Path(exists=True),
    required=True,
    help="Path to repository to index"
)
@click.option(
    "--log-level",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
    default="INFO",
    help="Log level for reindex operation"
)
def db_reindex(db_path: str, repo_path: str, log_level: str):
    """
    Rebuild the KuzuDB database from scratch.
    
    This performs a complete re-indexing of the codebase by parsing
    all files and recreating the database. Use with caution as this
    will replace the existing database.
    
    Examples:
        nabu db reindex --db-path ./nabu.kuzu --repo-path .
        nabu db reindex --db-path ./nabu.kuzu --repo-path /path/to/code --log-level DEBUG
    """
    from pathlib import Path
    import nabu.main
    from nabu.db import KuzuConnectionManager
    
    # Configure logging
    logging.basicConfig(
        level=getattr(logging, log_level),
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    logger = logging.getLogger(__name__)
    
    db_path_obj = Path(db_path)
    repo_path_obj = Path(repo_path)

    # Validate paths
    _validate_dir_or_exit(repo_path_obj, f"Repository path does not exist: {repo_path}")

    if db_path_obj.is_dir():
        _print_error(f"Database path must be a file, not a directory: {db_path}")
        sys.exit(1)
    
    # Ensure db directory exists
    db_path_obj.parent.mkdir(exist_ok=True, parents=True)
    
    try:
        click.echo(f"🔄 Reindexing repository: {repo_path_obj.resolve()}")
        click.echo(f"📊 Target database: {db_path_obj}")
        
        # Remove existing database if it exists
        if db_path_obj.exists():
            db_path_obj.unlink()
            db_path_obj.with_suffix(".wal").unlink(missing_ok=True)
            db_path_obj.with_suffix(".wal.shadow").unlink(missing_ok=True)
            logger.info("Removed existing database file")
        
        # Start reindex
        start_time = time.time()
        nabu.main.parse_codebase(
            codebase_path=str(repo_path_obj.resolve()),
            output_db=str(db_path_obj)
        )
        elapsed = time.time() - start_time
        
        # Get stats
        db_manager = KuzuConnectionManager.get_instance(str(db_path_obj))
        result = db_manager.execute("MATCH (n:Frame) RETURN n.type as type, count(*) as count")

        click.echo(f"\n✅ Database reindexed successfully in {elapsed:.2f}s")
        click.echo(f"📁 Database location: {db_path_obj.resolve()}")

        if result:
            df = result.get_as_df()
            click.echo(f"\n📊 Frame Statistics:")
            total_frames = 0
            for _, row in df.iterrows():
                count = int(row['count'])
                total_frames += count
                click.echo(f"   • {row['type']}: {count}")
            click.echo(f"\n   Total frames: {total_frames}")

        db_manager.close()

    except Exception as e:
        click.echo(f"\n❌ Error during reindex: {e}", err=True)
        logger.error(f"Reindex failed: {e}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    cli()
