# gimp-mcp-fast

**Zero-dependency, dual-mode (live GUI + warm headless) high-performance MCP server for GIMP 3.x.**

Let AI assistants (Antigravity, Claude Desktop, Claude Code, OpenAI Codex CLI, Cursor, Gemini CLI) edit images directly in GIMP 3.x with sub-millisecond local IPC, atomic undo-safe batching, non-destructive `Gimp.DrawableFilter` layers, cached WebP/JPEG/PNG visual snapshots, and full on-demand access to GIMP's Procedural Database (PDB) and GEGL operations.

---

## Why `gimp-mcp-fast`?

| Feature | Typical GIMP MCP servers | `gimp-mcp-fast` |
|---|---|---|
| **Runtime dependencies** | `uv` + `mcp`/`fastmcp` + `pydantic` (~0.5–1.5s startup) | **Zero** (100% Python 3.10+ stdlib, ~20ms startup) |
| **Execution modes** | Live GUI plugin only | **Dual-mode**: live GUI bridge **and** warm headless worker (`gimp -i`) |
| **Flatpak & multi-OS** | Often hardcoded `~/.config/GIMP/3.0` | Auto-detects native Linux/macOS/Windows **and** Flatpak (`org.gimp.GIMP`), including 3.2+ |
| **IPC transport** | Unauthenticated TCP port (`9877`) | Private **`AF_UNIX` socket** (`0600` in `0700` dir) on POSIX; authenticated loopback TCP + CSPRNG token fallback |
| **Security model** | Often exposes arbitrary `eval`/`exec` | **No arbitrary code execution** (`pdb_call` blocks `python-fu-*`, `script-fu-*`, `*-eval`, `*-console`, `*-shell`, `*-server`, self-plugin, and `gimp-quit`); typed commands, path confinement (`GIMP_MCP_ALLOWED_ROOTS`), constant-time token check |
| **Wire protocol** | Ad-hoc / newline-delimited | 4-byte length-prefixed UTF-8 JSON framing (16 MiB cap) + persistent socket reuse |
| **LLM context footprint** | 56–80 flat tools | **22 cohesive tools** + `gimp_batch` (`$steps[i].field` chaining) + on-demand `pdb_search` / `pdb_call` |
| **Visual feedback** | Full-res PNG every turn | Downscaled **WebP/JPEG/PNG**, optional crop region, **LRU revision cache** (`<1ms` on unchanged state) |
| **GIMP 3.2 editing** | Mostly destructive PDB wrappers | Native **non-destructive `Gimp.DrawableFilter`**, masks, blend modes, text layers, lossless XCF checkpoint undo/redo & atomic rollback |

## Measured Performance

Measured on Linux with Python 3.12 and GIMP 3.2.8 (Flatpak):

- **Local IPC (`AF_UNIX`, 500 `ping` calls):** `0.097 ms` min · `0.116 ms` avg · `0.140 ms` p95
- **Local IPC (authenticated loopback TCP + CSPRNG token, 500 `ping` calls):** `0.214 ms` min · `0.328 ms` avg · `0.497 ms` p95
- **Full test suite (54 unit tests passing; live GIMP 3.2.8 headless end-to-end benchmark originally measured at `32/32` in `7.7 s`):** includes 6-step atomic batch, non-destructive filters, PNG export, WebP snapshot + cache hit, single-layer snapshot isolation, `GIMP_MCP_OUTPUT_DIR`, sRGB-to-linear pixel accuracy, PDB search/describe/call, `pdb_call` security denylist, masks, XCF checkpoint undo/redo, atomic rollback, and TCP RST/slow-drip bounds

---

## Quick Start

### 1. Check your environment
```bash
PYTHONPATH=src python3 -m gimp_mcp_fast doctor
```
Or after installing (`pip install -e .` / `pipx install .`):
```bash
gimp-mcp-fast doctor
```

### 2. Configure your MCP client

`gimp-mcp-fast` speaks standard **MCP JSON-RPC 2.0 over `stdio`** (`2025-11-25`, `2025-06-18`, `2025-03-26`, and `2024-11-05`), so it works out of the box with any MCP-compatible client.

Generate a JSON snippet automatically (add `--output-dir /path/to/output/dir` to include `GIMP_MCP_OUTPUT_DIR`):
```bash
PYTHONPATH=src python3 -m gimp_mcp_fast config --client antigravity --mode auto
```

#### Antigravity (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "gimp": {
      "command": "python3",
      "args": ["-m", "gimp_mcp_fast", "serve", "--mode", "auto"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/gimp-mcp-fast/src",
        "GIMP_MCP_OUTPUT_DIR": "/path/to/output/dir"
      }
    }
  }
}
```

#### Claude Code
```bash
claude mcp add \
  --env PYTHONPATH=/absolute/path/to/gimp-mcp-fast/src \
  --env GIMP_MCP_OUTPUT_DIR=/path/to/output/dir \
  --transport stdio gimp \
  -- python3 -m gimp_mcp_fast serve --mode auto
```
*(Or add the server under `mcpServers` in `~/.claude.json` / `.mcp.json` with `"type": "stdio"`.)*

#### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "gimp": {
      "command": "python3",
      "args": ["-m", "gimp_mcp_fast", "serve", "--mode", "auto"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/gimp-mcp-fast/src",
        "GIMP_MCP_OUTPUT_DIR": "/path/to/output/dir"
      }
    }
  }
}
```

#### OpenAI Codex CLI
```bash
codex mcp add gimp \
  --env PYTHONPATH=/absolute/path/to/gimp-mcp-fast/src \
  --env GIMP_MCP_OUTPUT_DIR=/path/to/output/dir \
  -- python3 -m gimp_mcp_fast serve --mode auto
```
Or in `~/.codex/config.toml` (inspect connected servers with `/mcp` inside Codex):
```toml
[mcp_servers.gimp]
command = "python3"
args = ["-m", "gimp_mcp_fast", "serve", "--mode", "auto"]

[mcp_servers.gimp.env]
PYTHONPATH = "/absolute/path/to/gimp-mcp-fast/src"
GIMP_MCP_OUTPUT_DIR = "/path/to/output/dir"
```

> **Tip:** If you run multiple MCP clients concurrently in `headless` mode, give each client its own `GIMP_MCP_RUNTIME_DIR` so their workers do not share the same socket/state directory. In `live` GUI mode, clients can share the same running GIMP bridge.

### 3. Modes
- **`--mode auto` (default):** Connects to a live GIMP GUI session if running; otherwise spawns a **warm headless GIMP 3.x worker** automatically (zero plugin install needed!).
- **`--mode headless`:** Always runs via a managed warm headless GIMP 3.x worker.
- **`--mode live`:** Connects only to an active GIMP GUI session with the bridge plugin started.

### 4. Optional: Install the Live GUI Bridge Plugin
To watch edits happen live inside GIMP's window:
```bash
PYTHONPATH=src python3 -m gimp_mcp_fast install-plugin
```
Restart GIMP, then click **Tools → MCP Fast Bridge → Start MCP Fast Bridge**.

The installed plugin bundle (`plug-ins/gimp-mcp-fast/`) is 100% self-contained and stdlib-only, so it works inside GIMP's sandboxed Python runtime and **Flatpak** (auto-detecting `~/.config/GIMP/3.2/plug-ins/gimp-mcp-fast/` when `org.gimp.GIMP` exposes `xdg-config/GIMP:create`, or `~/.var/app/org.gimp.GIMP/config/GIMP/3.2/plug-ins/gimp-mcp-fast/` otherwise).

---

## Tool Catalog (22 Tools)

- **Bridge & state:** `gimp_status`, `image_list`, `image_info`, `undo_redo`
- **Image lifecycle & canvas:** `image_create`, `image_open`, `image_save`, `image_close`, `image_transform`
- **Layers & masks:** `layer_create`, `layer_update`, `layer_mask`, `text_layer`
- **Selections & drawing:** `selection`, `draw`
- **Color & non-destructive filters:** `color_adjust`, `filter_apply`, `filter_manage`
- **Visual preview & orchestration:** `gimp_snapshot`, `gimp_batch`
- **Full PDB/GEGL escape hatch (typed, no `eval`):** `pdb_search`, `pdb_call`

### Atomic Batch Example
Create an image, add centered headline text, attach a non-destructive drop shadow, export PNG, and return a WebP snapshot in **one round-trip**:

```json
{
  "tool": "gimp_batch",
  "arguments": {
    "atomic": true,
    "steps": [
      {"tool": "image_create", "params": {"width": 1200, "height": 630, "background": "#101828"}},
      {"tool": "text_layer", "params": {"image_id": "$steps[0].image_id", "text": "Hello GIMP 3.2", "size": 72, "color": "#FFFFFF", "x": 120, "y": 260}},
      {"tool": "filter_apply", "params": {"image_id": "$steps[0].image_id", "layer_id": "$steps[1].layer_id", "filter": "drop_shadow", "non_destructive": true}},
      {"tool": "image_save", "params": {"image_id": "$steps[0].image_id", "path": "/path/to/banner.png"}},
      {"tool": "gimp_snapshot", "params": {"image_id": "$steps[0].image_id", "format": "webp", "max_dim": 800}}
    ]
  }
}
```

- `undo_redo` provides `checkpoint`, `undo`, `redo`, and `clear_history` using bounded lossless XCF checkpoints (up to 8 per image, cleaned automatically on image close and server shutdown), because GIMP 3.x removed `gimp-image-undo`/`gimp-image-redo` from `libgimp`.
- Atomic `gimp_batch` (`atomic=true`) wraps operations in a GIMP undo group for GUI `Ctrl+Z` **and** automatically rolls back in-place from a checkpoint if any step fails (pass top-level `image_id` when mutating an existing image so rollback is armed before step 0).

---

## Security & Configuration

- `GIMP_MCP_OUTPUT_DIR`: Optional default output directory for `image_save` (relative filenames like `banner.png` and omitted paths for unsaved images resolve here, blocking `../` escapes). Also surfaced in `gimp_status` so AI assistants automatically know your preferred save folder.
- `GIMP_MCP_RUNTIME_DIR`: Override private runtime directory for sockets and state (default: `/tmp/gimp-mcp-fast-<uid>` on POSIX for seamless host + Flatpak sharing, with `0700` owner-only and non-symlink verification).
- `GIMP_MCP_ALLOWED_ROOTS`: Optional `os.pathsep`-separated list of directories that `image_open`, `image_save`, and `GFile` PDB args are confined to (resolves symlinks to block escapes).
- `GIMP_MCP_GIMP_BIN`: Override auto-detected GIMP executable path.
- Unix sockets are created with mode `0600` inside a `0700` directory; TCP fallback binds only to `127.0.0.1` and enforces a CSPRNG bearer token compared via `hmac.compare_digest`.

---

## Development, Testing & Benchmark

```bash
# Run unit tests (zero dependencies required)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Benchmark local IPC round-trip latency
PYTHONPATH=src python3 -m gimp_mcp_fast bench --transport unix --iterations 500
PYTHONPATH=src python3 -m gimp_mcp_fast bench --transport tcp --iterations 500

# Optional live headless GIMP 3.2 integration test
GIMP_MCP_TEST_LIVE=1 PYTHONPATH=src python3 -m unittest tests.test_gimp_live_integration -v
```

---

## License

MIT — see [LICENSE](LICENSE).
