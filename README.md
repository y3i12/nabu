## nabu

MCP server that exposes code intelligence tools (semantic/FTS search and structural view). Acts a codebase search engine mixed with a code "outline" from an IDE. Reduces token usage and increases model capability to understand current architecture. Supports Python, Java, C++ and Perl.

## Current state

**Working but not production ready**. The documentation is nonexistent (Claude can explain how it works). Tests constitute of example source files from early development to test the frame generation structure in different languages (it was left on purpose to create noise for the agent).

Agin: this project, being an unstable prototype, **IS NOT RECOMMENDED FOR PRODUCTION ENVIRONMENTS**. You can use it **at your own risk**.

This project is specifically designed to work with `Claude Code`, but I belive it can be easily adapted to work with other `cli`.

## Installation

Install from source (`.venv` is recommended):

```bash
$ git clone https://github.com/y3i12/nabu.git
$ cd nabu
$ pip install -r requirements.txt
$ pip install -e .
```

On startup `nabu` mcp should index the active codebase. Indexing `nabu` + `nisaba` takes about 45 seconds on an `13th Gen Intel(R) Core(TM) i9-13900HX` with `NVIDIA GeForce RTX 4060 Laptop GPU`.

For manual indexation:
```bash
# Create database
nabu db reindex --db-path ./my_project.kuzu --repo-path /path/to/your/code
```

### MCP Config

Change `.mcp.json` to contain:
```json
{
  "mcpServers": {
    "nabu": {
      "command": "python",
      "args": [
        "-m",            "nabu.mcp.server",
        "--codebase",    "nabu:/path/to_codebase/:/path/to/database.kuzu:active:true",
        "--context",     "development",
        "--dev-mode"
      ],
      "env": {
        "NABU_LOG_LEVEL": "INFO",
        "NABU_MODEL_CACHE": "/path/to/nabu_nisaba/.nabu/hf_cache/"
      }
    }
  }
}
```

---

## Backstage: How it works

TreeSitter is used to parse code, and a common `Frame`work establishes a common semantic view for different languages: packages == namespaces; structs == classes; methods == functions. The parsing process creates a tree of semantic frames, connected by edges that are either result of the explicit structural containment relationship (package contains classes, classes contains methods), or have semantic relationship (inherits, templates, imports, ...). The frame granularity goes until control statements and doesn't capture implementation details, as they are stored in a content field that can be read by the LLM.

Each Frame is passed through 2 different models for semantic extraction (GraphCodeBERT and UniXcoder), and merged by applying Pythagorean^3 into a single embedding output, which is stored in the database along frame FTS indexes, enabling RRF between vector search and FTS.

Tools expose structural views of the indexed source code, giving a "map" of the current structure, enabling easy access to symbols, explicit view of semantic relationships, allowing implementation patterns to be consulted and preserved.

 **`nabu` departs from the principle: _tools give information, agents take decisions_**


---

⚠️ It might contain traces of unverified zSLOP ⚠️