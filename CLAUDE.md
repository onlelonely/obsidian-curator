# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Obsidian Local Curator is a Python CLI tool that uses **local LLM inference (Ollama)** to automatically curate Obsidian vault notes by:
- Generating/updating YAML frontmatter (tags, category, summary)
- Maintaining a **controlled tag ontology** to prevent tag fragmentation
- Preserving user data safety through dry-run and backup mechanisms

### Design Principles

1. **Safety First:** Never lose user data. Always backup before write.
2. **Tag Hygiene:** Prevent tag explosion through strict governance.
3. **Path-First Category:** Use directory structure as primary category signal, LLM as fallback.
4. **Idempotent:** Re-running should not change already-curated files.
5. **Human-in-the-Loop:** New tags require explicit approval (unless configured otherwise).

## Technical Stack

| Component | Choice | Purpose |
|-----------|--------|---------|
| Language | Python 3.10+ | Type hints, match statements |
| LLM Engine | Ollama | Local, privacy-preserving inference |
| LLM Model | `qwen3:14b` | Good JSON compliance, fits 16GB VRAM |
| Embedding Model | `nomic-embed-text` | Better for technical/scientific terms |
| Frontmatter | `python-frontmatter` | Safe YAML handling |
| Fuzzy Match | `rapidfuzz` | Fast Levenshtein distance |
| Semantic Match | `sentence-transformers` | GPU-accelerated cosine similarity |
| Validation | `pydantic` | Schema enforcement for LLM output |
| CLI | `typer` | Modern CLI with auto-help |

## Project Structure

```
curator/
├── __init__.py
├── main.py              # CLI entry point (typer app)
├── config.py            # Pydantic config model
├── gatekeeper.py        # Tag governance logic
├── analyzer.py          # LLM interaction
├── executor.py          # File read/write operations
├── embeddings.py        # Semantic matching utilities
└── schemas.py           # Pydantic models for LLM output
```

### Key Data Files

- `config.yaml` - User configuration for vault path, LLM settings, tag policy
- `tags_registry.json` - Tag ontology (canonical/alias/blocked tags)
- `tags_embeddings.pkl` - Cached embeddings for canonical tags
- `curator_log.csv` - Modification history
- `new_tags_proposed.csv` - Pending tags for human review
- `.backup/` - Pre-modification backups

## Development Commands

### Installation
```bash
# Install dependencies
pip install -r requirements.txt

# Ensure Ollama is running with required models
ollama pull qwen3:14b
ollama pull nomic-embed-text
```

### Running the Curator
```bash
# Always start with dry-run mode for safety
python -m curator run --dry-run --max-files 10

# Run without dry-run (writes changes)
python -m curator run --no-dry-run --max-files 50

# Override config settings
python -m curator run --dry-run --max-files 20
```

### Tag Management Commands
```bash
# Review proposed tags awaiting approval
python -m curator show-pending-tags

# Show current tag registry status
python -m curator dump-registry

# Restore from backup (placeholder)
python -m curator restore --from-log-line N
```

### Testing Individual Components
```bash
# Test tag normalization
python -c "from curator.gatekeeper import TagGatekeeper; print(TagGatekeeper.normalize('RNA-Seq / Analysis'))"

# Test LLM output parsing
python -c "from curator.analyzer import LLMAnalyzer; analyzer = LLMAnalyzer(config); result = analyzer.analyze('test content')"
```

## Architecture

### Core Components

#### 1. TagGatekeeper (`gatekeeper.py`)
**Purpose:** Enforce tag hygiene and prevent tag fragmentation

**Pipeline:**
1. Normalize tag string (lowercase, hyphens, strip special chars)
2. Check if blocked
3. Resolve via alias mapping
4. Check exact match in canonical tags
5. Fuzzy match (rapidfuzz, threshold 0.90)
6. Semantic match (embeddings, threshold 0.85)
7. Handle new tags (auto-accept or propose for review)

**Critical Methods:**
- `normalize(tag: str)` - Standard tag normalization
- `resolve_tag(raw_tag: str)` - Full resolution pipeline
- `process_tags(raw_tags: list)` - Batch processing with deduplication

#### 2. LLMAnalyzer (`analyzer.py`)
**Purpose:** Interact with Ollama for note analysis

**Workflow:**
1. Truncate long content (keep head + tail)
2. Build prompt with allowed categories
3. Call Ollama API with retries
4. Extract JSON from response (handles markdown blocks)
5. Validate with Pydantic schema

**Critical Configuration:**
- Temperature: 0.3 (deterministic output)
- Max retries: 3
- Timeout: 120 seconds

#### 3. FileExecutor (`executor.py`)
**Purpose:** All file operations and logging

**Responsibilities:**
- Scan vault for markdown files (respects exclusions)
- Read/write frontmatter using `python-frontmatter`
- Create timestamped backups before modification
- Rotate old backups (keeps N most recent)
- Log all changes to CSV
- Handle merge vs. overwrite for tags/category/summary

**Safety Features:**
- Backup before every write
- Dry-run mode support
- Skip files with certain status values
- Preserve existing data based on config

#### 4. Main CLI (`main.py`)
**Purpose:** Orchestrate the curation workflow

**Processing Loop:**
```python
for file in vault:
    1. Read frontmatter
    2. Skip if status is "done"/"frozen"/"manual"
    3. Call LLM analyzer
    4. Process tags through gatekeeper
    5. Determine category (path-first, then LLM)
    6. Update frontmatter (respecting merge settings)
    7. Log changes
```

### Category Determination Strategy

**Path-First Approach:**
1. Check file path against `category_rules` patterns (first match wins)
2. If no pattern matches, use LLM suggestion (if valid)
3. Fallback to `default_category`

Example:
- File: `Resources/Papers/smith2024.md` → Category: "Resources"
- File: `Inbox/quick-note.md` → Category: "Inbox"
- File: `Teaching/Lecture1.md` → Category: "Efforts"

### Tag Governance

**Normalization Rules:**
- Lowercase
- Replace spaces/slashes with hyphens
- Remove special characters except hyphens
- Collapse multiple hyphens

**Resolution Hierarchy:**
1. Blocked tags → Reject
2. Alias mapping → Use canonical
3. Exact match → Accept
4. Fuzzy match (>90% similarity) → Use canonical
5. Semantic match (>0.85 cosine similarity) → Use canonical
6. New tag → Auto-accept OR propose for review

**Example:**
- Input: "RNA-Seq" → Normalized: "rna-seq" → Alias: "rnaseq"
- Input: "next generation sequencing" → Fuzzy: "ngs"
- Input: "scRNA" → Semantic: "single-cell"

## Implementation Priority

When implementing this project:

1. **Start with `schemas.py`** - Define Pydantic models for LLMOutput, TagRegistryEntry, CurationLogEntry
2. **Implement `executor.py`** - File I/O is fundamental and can be tested independently
3. **Implement `gatekeeper.py`** - Tag logic is the core value proposition
4. **Implement `analyzer.py`** - LLM interaction with retry logic
5. **Wire together in `main.py`** - CLI orchestration with typer
6. **Test with dry-run** - Safety verification

## Critical Implementation Notes

### Always Use python-frontmatter
Never parse YAML manually. Use `frontmatter.load()` and `frontmatter.dumps()`.

### Default to Dry-Run
The config should default to `dry_run: true`. Users must explicitly enable writes.

### Backup Before Every Write
No exceptions. Create timestamped backups in `.backup/` directory with preserved path structure.

### Sequential LLM Calls
Process files one at a time to avoid VRAM exhaustion. Target hardware is NVIDIA RTX 5070 Ti (16GB VRAM).

### Normalize Tags Consistently
Use `TagGatekeeper.normalize()` everywhere. Same logic for input tags and canonical tags.

### Log Everything
Every file processed should have an entry in `curator_log.csv` for debugging and auditing.

### Error Handling Philosophy
- **Ollama not responding** → Retry with backoff, then skip file
- **Invalid JSON from LLM** → Retry up to 3 times, then skip
- **File read error** → Log and skip
- **Frontmatter parse error** → Log and skip
- **Never crash the entire run** for one bad file

## Configuration Notes

### Key Config Sections

**Tag Policy:**
- `fuzzy_threshold`: 0.90 (Levenshtein ratio)
- `semantic_threshold`: 0.85 (cosine similarity)
- `auto_accept_new_tags`: false (requires human review)
- `blocked_tags`: Generic tags like "note", "idea", "misc"

**Frontmatter Behavior:**
- `merge_existing_tags`: true (union of old + new)
- `overwrite_summary`: false (keep existing)
- `overwrite_category`: false (keep existing)
- `skip_if_status`: ["done", "frozen", "manual"]

**Processing Control:**
- `selection_mode`: "all" | "modified" | "random"
- `modified_since_days`: 30 (for mode="modified")
- `dry_run`: true (default)

## Performance Considerations

- **Embedding cache is critical** - Store in `tags_embeddings.pkl` to avoid recomputing
- **Fuzzy matching is O(n)** per tag - acceptable for <1000 canonical tags
- **Semantic matching is O(n)** per tag - consider ANN index if >5000 tags
- **LLM is the bottleneck** - expect ~2-5 seconds per file
- **Sequential processing** - One file at a time to manage VRAM

## Common Pitfalls to Avoid

1. **Don't parse frontmatter manually** - Use `python-frontmatter` library
2. **Don't skip backups** - Always backup before modification
3. **Don't assume JSON is clean** - LLM may wrap in markdown code blocks
4. **Don't ignore normalization** - Apply to both inputs and lookups
5. **Don't crash on errors** - Log and continue to next file
6. **Don't cache embeddings incorrectly** - Invalidate when canonical tags change
7. **Don't forget path-first** - Category rules check file path before LLM
