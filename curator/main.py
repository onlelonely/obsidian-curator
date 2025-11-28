#!/usr/bin/env python3
"""
Obsidian Local Curator - Main Entry Point

Usage:
    python -m curator run [--dry-run] [--max-files N]
    python -m curator show-pending-tags
    python -m curator dump-registry
    python -m curator restore --from-log-line N
"""
import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
import yaml
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from .gatekeeper import TagGatekeeper
from .analyzer import LLMAnalyzer
from .executor import FileExecutor

app = typer.Typer(help="Obsidian vault curator with local LLM")
console = Console()


def load_config(config_path: Path) -> dict:
    """Load configuration from YAML file."""
    with open(config_path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def determine_category(
    file_path: Path,
    vault_path: Path,
    category_rules: list[dict],
    llm_category: Optional[str],
    allowed_categories: list[str],
    default_category: str
) -> str:
    """
    Determine category using path-first strategy.

    Priority:
    1. Path pattern match
    2. LLM suggestion (if valid)
    3. Default category
    """
    rel_path = str(file_path.relative_to(vault_path))

    # Check path patterns
    for rule in category_rules:
        if rule["pattern"] in rel_path:
            return rule["category"]

    # Use LLM suggestion if valid
    if llm_category and llm_category in allowed_categories:
        return llm_category

    return default_category


@app.command()
def run(
    config: Path = typer.Option(
        Path("config.yaml"),
        "--config", "-c",
        help="Path to configuration file"
    ),
    dry_run: Optional[bool] = typer.Option(
        None,
        "--dry-run/--no-dry-run",
        help="Override dry_run setting in config"
    ),
    max_files: Optional[int] = typer.Option(
        None,
        "--max-files", "-n",
        help="Override max_files_per_run setting"
    )
):
    """Run the curator on the vault."""

    # Load configuration
    cfg = load_config(config)

    # Apply CLI overrides
    if dry_run is not None:
        cfg["processing"]["dry_run"] = dry_run
    if max_files is not None:
        cfg["processing"]["max_files_per_run"] = max_files

    is_dry_run = cfg["processing"]["dry_run"]

    if is_dry_run:
        console.print("[yellow]DRY RUN MODE - No files will be modified[/yellow]")

    # Initialize components
    vault_path = Path(cfg["vault"]["path"])
    registry_path = Path("tags_registry.json")
    embeddings_path = Path(cfg["embeddings"]["cache_path"])

    gatekeeper = TagGatekeeper(
        registry_path=registry_path,
        config=cfg["tag_policy"],
        embeddings_cache_path=embeddings_path
    )

    analyzer = LLMAnalyzer({
        **cfg["ollama"],
        **cfg["llm"],
        "allowed_categories": cfg.get("allowed_categories", [])
    })

    executor = FileExecutor(cfg)

    # Processing stats
    stats = {
        "processed": 0,
        "skipped": 0,
        "errors": 0,
        "new_tags_proposed": 0
    }

    # Main processing loop
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console
    ) as progress:

        task = progress.add_task("Scanning vault...", total=None)
        files = list(executor.scan_files())
        progress.update(task, total=len(files), description=f"Processing {len(files)} files...")

        for file_path in files:
            progress.update(task, advance=1, description=f"Processing: {file_path.name}")

            try:
                # Read file
                post, content = executor.read_note(file_path)

                # Check skip conditions
                if executor.should_skip(post):
                    stats["skipped"] += 1
                    continue

                # Get existing values
                old_tags = executor.get_existing_tags(post)
                old_category = executor.get_existing_category(post)
                old_summary = executor.get_existing_summary(post)

                # Call LLM (with existing tags for context)
                llm_result, error = analyzer.analyze(content, registry_path)

                if error:
                    console.print(f"[red]Error processing {file_path.name}: {error}[/red]")
                    executor.log_change(
                        file_path, "error", old_tags, [],
                        old_category, None, False, error
                    )
                    stats["errors"] += 1
                    continue

                # Process tags through gatekeeper
                accepted_tags, pending_tags = gatekeeper.process_tags(llm_result.tags)

                # Log pending tags
                for pending in pending_tags:
                    executor.log_proposed_tag(
                        pending["proposed_tag"],
                        pending["original_input"],
                        file_path
                    )
                    stats["new_tags_proposed"] += 1

                # Determine category (path-first)
                new_category = determine_category(
                    file_path,
                    vault_path,
                    cfg.get("category_rules", []),
                    llm_result.category,
                    cfg.get("allowed_categories", []),
                    cfg.get("default_category", "Resources")
                )

                # Determine if summary should be added
                new_summary = llm_result.summary if not old_summary else None

                # Update frontmatter
                executor.update_frontmatter(
                    file_path, post,
                    accepted_tags, new_category, new_summary
                )

                # Log change
                executor.log_change(
                    file_path,
                    "curated" if not is_dry_run else "dry_run",
                    old_tags, accepted_tags,
                    old_category, new_category,
                    new_summary is not None
                )

                stats["processed"] += 1

            except Exception as e:
                console.print(f"[red]Unexpected error with {file_path}: {e}[/red]")
                stats["errors"] += 1

    # Print summary
    console.print("\n[bold]Curation Complete![/bold]")
    table = Table(title="Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", style="green")
    table.add_row("Files Processed", str(stats["processed"]))
    table.add_row("Files Skipped", str(stats["skipped"]))
    table.add_row("Errors", str(stats["errors"]))
    table.add_row("New Tags Proposed", str(stats["new_tags_proposed"]))
    console.print(table)

    if stats["new_tags_proposed"] > 0:
        console.print(f"\n[yellow]Review proposed tags in: {executor.proposed_tags_file}[/yellow]")


@app.command()
def show_pending_tags():
    """Display tags pending human review."""
    pending_file = Path("new_tags_proposed.csv")

    if not pending_file.exists():
        console.print("[green]No pending tags![/green]")
        return

    import csv

    table = Table(title="Pending Tags for Review")
    table.add_column("Proposed Tag", style="cyan")
    table.add_column("Original Input", style="dim")
    table.add_column("Example File", style="blue")
    table.add_column("First Seen", style="green")

    with open(pending_file, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            table.add_row(
                row["proposed_tag"],
                row["original_input"],
                row["example_file"],
                row["first_seen_at"][:10]  # Just date
            )

    console.print(table)
    console.print("\n[dim]To accept a tag, add it to tags_registry.json[/dim]")


@app.command()
def dump_registry():
    """Show current tag registry status."""
    registry_path = Path("tags_registry.json")

    if not registry_path.exists():
        console.print("[red]Registry file not found![/red]")
        return

    import json

    with open(registry_path, 'r', encoding='utf-8') as f:
        registry = json.load(f)

    # Canonical tags
    console.print("\n[bold cyan]Canonical Tags[/bold cyan]")
    tags = registry.get("canonical_tags", [])
    console.print(", ".join(sorted(tags)))
    console.print(f"[dim]Total: {len(tags)}[/dim]")

    # Aliases
    console.print("\n[bold cyan]Aliases[/bold cyan]")
    aliases = registry.get("aliases", {})
    for alias, canonical in sorted(aliases.items()):
        console.print(f"  {alias} → {canonical}")
    console.print(f"[dim]Total: {len(aliases)}[/dim]")

    # Blocked
    console.print("\n[bold cyan]Blocked Tags[/bold cyan]")
    blocked = registry.get("blocked", [])
    console.print(", ".join(sorted(blocked)))


# ========== Tag Review Helper Functions ==========

@dataclass
class TagReviewEntry:
    """Represents a unique tag with all its occurrences."""
    normalized_tag: str
    original_variations: set[str]
    example_files: list[str]
    occurrence_count: int
    first_seen: datetime
    csv_row_indices: list[int]


class DecisionTracker:
    """Tracks user decisions during review session."""

    def __init__(self):
        self.accepted: set[str] = set()
        self.rejected: set[str] = set()
        self.skipped: set[str] = set()
        self.csv_updates: dict[int, str] = {}

    def record_decision(self, tag: str, decision: str, row_indices: list[int]):
        """Record a decision and track which CSV rows to update."""
        if decision == 'accept':
            self.accepted.add(tag)
            for idx in row_indices:
                self.csv_updates[idx] = 'approved'
        elif decision == 'reject':
            self.rejected.add(tag)
            for idx in row_indices:
                self.csv_updates[idx] = 'rejected'
        elif decision == 'skip':
            self.skipped.add(tag)
            for idx in row_indices:
                self.csv_updates[idx] = 'skipped'


def load_and_group_tags(csv_path: Path) -> list[TagReviewEntry]:
    """
    Load CSV and group by normalized tag.

    Returns list of TagReviewEntry objects, one per unique normalized tag.
    """
    rows = []
    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            rows.append((idx, row))

    # Group by normalized tag
    tag_groups: dict[str, TagReviewEntry] = {}

    for idx, row in rows:
        proposed = row['proposed_tag']
        original = row['original_input']
        file_path = row['example_file']
        timestamp = datetime.fromisoformat(row['first_seen_at'])

        # Normalize using TagGatekeeper
        normalized = TagGatekeeper.normalize(proposed)

        if normalized not in tag_groups:
            tag_groups[normalized] = TagReviewEntry(
                normalized_tag=normalized,
                original_variations={original},
                example_files=[file_path],
                occurrence_count=1,
                first_seen=timestamp,
                csv_row_indices=[idx]
            )
        else:
            entry = tag_groups[normalized]
            entry.original_variations.add(original)
            entry.example_files.append(file_path)
            entry.occurrence_count += 1
            entry.csv_row_indices.append(idx)
            if timestamp < entry.first_seen:
                entry.first_seen = timestamp

    return list(tag_groups.values())


def sort_tag_entries(entries: list[TagReviewEntry], sort_by: str) -> list[TagReviewEntry]:
    """Sort entries based on user preference."""
    if sort_by == "count":
        return sorted(entries, key=lambda e: e.occurrence_count, reverse=True)
    elif sort_by == "alpha":
        return sorted(entries, key=lambda e: e.normalized_tag)
    elif sort_by == "recent":
        return sorted(entries, key=lambda e: e.first_seen, reverse=True)
    else:
        return entries


def display_tag_prompt(entry: TagReviewEntry, current: int, total: int):
    """Display tag information and prompt for decision using Rich."""
    console.print(f"\n[bold cyan]━━━ Tag {current}/{total} ━━━[/bold cyan]")
    console.print(f"[bold yellow]{entry.normalized_tag}[/bold yellow]")
    console.print(f"[dim]Appears {entry.occurrence_count} times[/dim]")

    # Show original variations
    if len(entry.original_variations) > 1:
        console.print(f"\n[dim]Original forms:[/dim]")
        for var in sorted(entry.original_variations)[:5]:
            console.print(f"  • {var}")
        if len(entry.original_variations) > 5:
            console.print(f"  [dim]... and {len(entry.original_variations) - 5} more[/dim]")

    # Show example files (max 3)
    console.print(f"\n[dim]Example files:[/dim]")
    for file_path in entry.example_files[:3]:
        console.print(f"  • {Path(file_path).name}")
    if len(entry.example_files) > 3:
        console.print(f"  [dim]... in {len(entry.example_files) - 3} more files[/dim]")


def interactive_review_loop(
    entries: list[TagReviewEntry],
    gatekeeper: TagGatekeeper,
    batch_size: int
) -> DecisionTracker:
    """
    Main interactive review loop.

    Returns DecisionTracker with all user decisions.
    """
    tracker = DecisionTracker()
    total = len(entries)

    try:
        for idx, entry in enumerate(entries, start=1):
            # Display tag info
            display_tag_prompt(entry, idx, total)

            # Check if already in registry
            if entry.normalized_tag in gatekeeper.canonical_tags:
                console.print("[green]Already in canonical tags - skipping[/green]")
                continue
            if entry.normalized_tag in gatekeeper.blocked:
                console.print("[red]Already blocked - skipping[/red]")
                continue

            # Prompt for decision
            while True:
                choice = typer.prompt(
                    "\n[A]ccept / [R]eject / [S]kip / [Q]uit",
                    default="s"
                ).lower().strip()

                if choice in ['a', 'accept']:
                    tracker.record_decision(entry.normalized_tag, 'accept', entry.csv_row_indices)
                    console.print("[green]✓ Accepted[/green]")
                    break
                elif choice in ['r', 'reject']:
                    tracker.record_decision(entry.normalized_tag, 'reject', entry.csv_row_indices)
                    console.print("[red]✗ Rejected[/red]")
                    break
                elif choice in ['s', 'skip']:
                    tracker.record_decision(entry.normalized_tag, 'skip', entry.csv_row_indices)
                    console.print("[yellow]⊝ Skipped[/yellow]")
                    break
                elif choice in ['q', 'quit']:
                    console.print("\n[yellow]Saving progress and exiting...[/yellow]")
                    return tracker
                else:
                    console.print("[red]Invalid choice. Please enter A/R/S/Q[/red]")

            # Auto-save progress every batch_size tags
            if idx % batch_size == 0 and idx < total:
                console.print(f"\n[dim]Progress: {idx}/{total} reviewed[/dim]")
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted - saving progress...[/yellow]")
        return tracker

    return tracker


def update_registry(gatekeeper: TagGatekeeper, tracker: DecisionTracker, embeddings_cache_path: Path):
    """
    Update tags_registry.json with accepted/rejected tags.

    CRITICAL: Must sort canonical_tags, blocked, and alias keys.
    """
    # Add accepted tags to canonical
    for tag in tracker.accepted:
        if tag not in gatekeeper.canonical_tags:
            gatekeeper.canonical_tags.add(tag)
            # Add metadata
            gatekeeper.registry["metadata"][tag] = {
                "created_at": datetime.now().isoformat(),
                "source": "manual_review",
                "description": None
            }

    # Add rejected tags to blocked
    for tag in tracker.rejected:
        if tag not in gatekeeper.blocked:
            gatekeeper.blocked.add(tag)

    # Update registry dict with sorted fields
    gatekeeper.registry["canonical_tags"] = sorted(list(gatekeeper.canonical_tags))
    gatekeeper.registry["blocked"] = sorted(list(gatekeeper.blocked))

    # Sort aliases by key
    gatekeeper.registry["aliases"] = dict(sorted(gatekeeper.registry["aliases"].items()))

    # Invalidate embeddings cache
    if embeddings_cache_path and embeddings_cache_path.exists():
        embeddings_cache_path.unlink()
        console.print("[dim]Embeddings cache invalidated[/dim]")

    # Save to disk
    gatekeeper._save_registry()

    console.print(f"[green]✓ Registry updated: +{len(tracker.accepted)} canonical, +{len(tracker.rejected)} blocked[/green]")


def update_csv_with_status(csv_path: Path, tracker: DecisionTracker):
    """
    Update CSV file by adding 'status' column and marking processed rows.
    """
    # Read all rows
    rows = []
    fieldnames = None

    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames)
        for idx, row in enumerate(reader, start=1):
            rows.append((idx, row))

    # Add 'status' field if not present
    if 'status' not in fieldnames:
        fieldnames.append('status')

    # Update rows with decisions
    for idx, row in rows:
        if 'status' not in row:
            row['status'] = ''

        if idx in tracker.csv_updates:
            row['status'] = tracker.csv_updates[idx]

    # Write back to CSV
    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for _, row in rows:
            writer.writerow(row)

    console.print(f"[green]✓ CSV updated: {len(tracker.csv_updates)} rows marked[/green]")


def display_summary(tracker: DecisionTracker):
    """Display final summary table."""
    table = Table(title="Review Summary")
    table.add_column("Action", style="cyan")
    table.add_column("Count", style="green", justify="right")

    table.add_row("Accepted", str(len(tracker.accepted)))
    table.add_row("Rejected", str(len(tracker.rejected)))
    table.add_row("Skipped", str(len(tracker.skipped)))

    console.print("\n")
    console.print(table)

    if tracker.accepted:
        console.print("\n[bold green]Accepted tags:[/bold green]")
        for tag in sorted(tracker.accepted)[:20]:
            console.print(f"  • {tag}")
        if len(tracker.accepted) > 20:
            console.print(f"  [dim]... and {len(tracker.accepted) - 20} more[/dim]")

    if tracker.rejected:
        console.print("\n[bold red]Rejected tags:[/bold red]")
        for tag in sorted(tracker.rejected)[:20]:
            console.print(f"  • {tag}")
        if len(tracker.rejected) > 20:
            console.print(f"  [dim]... and {len(tracker.rejected) - 20} more[/dim]")


# ========== Tag Review Command ==========

@app.command()
def review_tags(
    config: Path = typer.Option(
        Path("config.yaml"),
        "--config", "-c",
        help="Path to configuration file"
    ),
    batch_size: int = typer.Option(
        20,
        "--batch", "-b",
        help="Auto-save progress every N tags"
    ),
    sort_by: str = typer.Option(
        "count",
        "--sort",
        help="Sort order: count (default), alpha, recent"
    )
):
    """
    Interactively review and approve/reject proposed tags.

    Commands:
    - (A)ccept: Add to canonical tags
    - (R)eject: Add to blocked tags
    - (S)kip: Leave for later
    - (Q)uit: Save progress and exit
    """
    # Load configuration
    cfg = load_config(config)

    # Initialize components
    registry_path = Path("tags_registry.json")
    embeddings_path = Path(cfg["embeddings"]["cache_path"])
    csv_path = Path(cfg["logging"]["proposed_tags_file"])

    # Check if CSV exists
    if not csv_path.exists():
        console.print("[yellow]No proposed tags file found.[/yellow]")
        return

    gatekeeper = TagGatekeeper(
        registry_path=registry_path,
        config=cfg["tag_policy"],
        embeddings_cache_path=embeddings_path
    )

    # Load and group tags
    console.print("[cyan]Loading proposed tags...[/cyan]")
    try:
        entries = load_and_group_tags(csv_path)
    except Exception as e:
        console.print(f"[red]Error reading CSV: {e}[/red]")
        raise typer.Exit(1)

    if not entries:
        console.print("[green]No tags to review![/green]")
        return

    # Sort entries
    entries = sort_tag_entries(entries, sort_by)

    # Filter out already-processed tags
    unprocessed = []
    for entry in entries:
        if (entry.normalized_tag not in gatekeeper.canonical_tags and
            entry.normalized_tag not in gatekeeper.blocked):
            unprocessed.append(entry)

    console.print(f"[cyan]Found {len(unprocessed)} unique tags to review (from {len(entries)} total)[/cyan]")

    if not unprocessed:
        console.print("[green]All tags have been processed![/green]")
        return

    # Interactive review
    console.print("\n[bold]Starting interactive review...[/bold]")
    console.print("[dim]Commands: (A)ccept | (R)eject | (S)kip | (Q)uit[/dim]\n")

    tracker = DecisionTracker()
    try:
        tracker = interactive_review_loop(unprocessed, gatekeeper, batch_size)
    except KeyboardInterrupt:
        console.print("\n[yellow]Review interrupted by user.[/yellow]")
        # tracker already has whatever decisions were made so far

    # Persist changes
    if tracker.accepted or tracker.rejected or tracker.skipped:
        console.print("\n[cyan]Saving changes...[/cyan]")

        try:
            # Update registry
            if tracker.accepted or tracker.rejected:
                update_registry(gatekeeper, tracker, embeddings_path)

            # Update CSV
            update_csv_with_status(csv_path, tracker)
        except Exception as e:
            console.print(f"[red]Error saving changes: {e}[/red]")
            raise

    # Display summary
    display_summary(tracker)

    console.print("\n[bold green]Review complete![/bold green]")


# ===========================
# Tag Ontology Consolidation
# ===========================

def load_tag_frequencies(csv_path: Path, min_freq: int) -> dict[str, int]:
    """
    Load tags from CSV with frequency counts.
    Returns: {tag: frequency} for tags with freq >= min_freq
    """
    from collections import Counter

    tag_counts = Counter()

    if not csv_path.exists():
        console.print(f"[red]CSV file not found: {csv_path}[/red]")
        return {}

    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            proposed = row.get('proposed_tag', '')
            if proposed:
                normalized = TagGatekeeper.normalize(proposed)
                tag_counts[normalized] += 1

    # Filter by minimum frequency
    filtered = {tag: count for tag, count in tag_counts.items()
                if count >= min_freq}

    console.print(f"[dim]Loaded {len(tag_counts)} unique tags, "
                  f"{len(filtered)} meet min frequency of {min_freq}[/dim]")

    return filtered


def compute_tag_embeddings(
    tags: list[str],
    embed_model_name: str,
    ollama_base_url: str
) -> 'numpy.ndarray':
    """
    Compute embeddings for all tags using Ollama embeddings API.
    """
    import numpy as np
    import requests
    from tqdm import tqdm

    console.print(f"[dim]Computing embeddings for {len(tags)} tags...[/dim]")

    embeddings = []
    url = f"{ollama_base_url}/api/embeddings"

    for tag in tqdm(tags, desc="Computing embeddings"):
        payload = {
            "model": embed_model_name,
            "prompt": tag
        }

        try:
            response = requests.post(url, json=payload, timeout=30)
            response.raise_for_status()
            embedding = response.json().get("embedding", [])

            if not embedding:
                console.print(f"[yellow]Warning: Empty embedding for tag '{tag}'[/yellow]")
                # Use zero vector as fallback
                embedding = [0.0] * 768  # nomic-embed-text has 768 dimensions

            embeddings.append(embedding)

        except Exception as e:
            console.print(f"[red]Error getting embedding for '{tag}': {e}[/red]")
            # Use zero vector as fallback
            embeddings.append([0.0] * 768)

    return np.array(embeddings)


def cluster_tags(
    tags: list[str],
    embeddings: 'numpy.ndarray',
    frequencies: dict[str, int],
    target_size: int,
    similarity_threshold: float
) -> dict[str, list[str]]:
    """
    Cluster tags using agglomerative clustering.

    Returns: {representative_tag: [cluster_members]}
    """
    from sklearn.cluster import AgglomerativeClustering
    from sklearn.metrics.pairwise import cosine_similarity
    import numpy as np

    console.print(f"[dim]Clustering {len(tags)} tags into ~{target_size} groups...[/dim]")

    # Compute similarity matrix
    sim_matrix = cosine_similarity(embeddings)

    # Convert to distance matrix
    dist_matrix = 1 - sim_matrix

    # Perform clustering
    n_clusters = min(target_size, len(tags))
    clustering = AgglomerativeClustering(
        n_clusters=n_clusters,
        metric='precomputed',
        linkage='average'
    )
    labels = clustering.fit_predict(dist_matrix)

    # Group tags by cluster
    clusters_by_id = {}
    for tag, label in zip(tags, labels):
        if label not in clusters_by_id:
            clusters_by_id[label] = []
        clusters_by_id[label].append(tag)

    # Select representative for each cluster (highest frequency)
    representatives = {}
    for cluster_id, cluster_tags in clusters_by_id.items():
        # Choose tag with highest frequency as representative
        rep = max(cluster_tags, key=lambda t: frequencies.get(t, 0))
        representatives[rep] = sorted(cluster_tags)

    console.print(f"[green]Created {len(representatives)} clusters[/green]")

    return representatives


def generate_ontology(
    clusters: dict[str, list[str]],
    frequencies: dict[str, int],
    all_tags: dict[str, int],
    min_frequency: int,
    existing_registry: dict
) -> dict:
    """
    Generate new tags_registry.json structure.
    """
    canonical_tags = sorted(clusters.keys())

    # Create aliases: cluster members → representative
    aliases = existing_registry.get("aliases", {})
    for rep, members in clusters.items():
        for tag in members:
            if tag != rep:
                aliases[tag] = rep

    # Sort aliases by key
    aliases = dict(sorted(aliases.items()))

    # Blocked: very low frequency tags (below min_frequency)
    blocked = set(existing_registry.get("blocked", []))
    for tag, count in all_tags.items():
        if count < min_frequency and tag not in canonical_tags:
            blocked.add(tag)

    # Metadata
    metadata = existing_registry.get("metadata", {})
    for tag in canonical_tags:
        if tag not in metadata:
            metadata[tag] = {
                "created_at": datetime.now().isoformat(),
                "source": "ontology_consolidation",
                "description": None,
                "cluster_size": len(clusters[tag]),
                "total_frequency": sum(frequencies.get(t, 0) for t in clusters[tag])
            }
        else:
            # Update existing metadata with cluster info
            metadata[tag]["cluster_size"] = len(clusters[tag])
            metadata[tag]["total_frequency"] = sum(frequencies.get(t, 0) for t in clusters[tag])

    return {
        "canonical_tags": canonical_tags,
        "aliases": aliases,
        "blocked": sorted(list(blocked)),
        "metadata": metadata
    }


def display_ontology_report(
    clusters: dict[str, list[str]],
    frequencies: dict[str, int],
    total_tags_before: int
):
    """
    Display consolidation report with Rich tables.
    """
    console.print("\n[bold cyan]Tag Ontology Consolidation Report[/bold cyan]\n")

    # Summary stats
    total_tags_after = len(clusters)
    reduction = (1 - total_tags_after / total_tags_before) * 100 if total_tags_before > 0 else 0

    console.print(f"Tags before: [yellow]{total_tags_before}[/yellow]")
    console.print(f"Tags after: [green]{total_tags_after}[/green]")
    console.print(f"Reduction: [cyan]{reduction:.1f}%[/cyan]\n")

    # Show top clusters
    sorted_clusters = sorted(
        clusters.items(),
        key=lambda x: sum(frequencies.get(t, 0) for t in x[1]),
        reverse=True
    )

    table = Table(title="Top 20 Tag Clusters by Frequency")
    table.add_column("Representative", style="cyan", width=25)
    table.add_column("Frequency", justify="right", style="green")
    table.add_column("Cluster Size", justify="right")
    table.add_column("Members", style="dim")

    for rep, members in sorted_clusters[:20]:
        total_freq = sum(frequencies.get(t, 0) for t in members)
        cluster_size = len(members)
        members_str = ", ".join(sorted(members)[:5])
        if len(members) > 5:
            members_str += f", ... (+{len(members) - 5})"

        table.add_row(
            rep,
            str(total_freq),
            str(cluster_size),
            members_str
        )

    console.print(table)


@app.command()
def build_ontology(
    config: Path = typer.Option(
        Path("config.yaml"),
        "--config", "-c",
        help="Path to configuration file"
    ),
    min_frequency: int = typer.Option(
        3,
        "--min-freq", "-f",
        help="Minimum tag occurrences to include"
    ),
    target_size: int = typer.Option(
        80,
        "--target", "-t",
        help="Target number of canonical tags"
    ),
    similarity_threshold: float = typer.Option(
        0.75,
        "--similarity", "-s",
        help="Cosine similarity threshold for clustering"
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Preview without saving"
    ),
):
    """
    Build consolidated tag ontology from proposed tags.

    Analyzes semantic similarity to cluster tags and selects
    broad, representative tags for the canonical set.
    """
    console.print("[bold]Building Tag Ontology[/bold]\n")

    # Load configuration
    cfg = load_config(config)

    # Paths
    registry_path = Path("tags_registry.json")
    csv_path = Path(cfg["logging"]["proposed_tags_file"])
    embeddings_cache_path = Path(cfg["embeddings"]["cache_path"])
    embed_model_name = cfg["ollama"]["embed_model"]

    # Load existing registry
    if registry_path.exists():
        with open(registry_path, 'r', encoding='utf-8') as f:
            existing_registry = json.load(f)
    else:
        existing_registry = {
            "canonical_tags": [],
            "aliases": {},
            "blocked": [],
            "metadata": {}
        }

    # Step 1: Load and filter tags
    console.print(f"[bold]Step 1:[/bold] Loading proposed tags from CSV...")
    all_tag_frequencies = load_tag_frequencies(csv_path, min_freq=1)

    if not all_tag_frequencies:
        console.print("[red]No tags found in CSV. Run curator first to collect tags.[/red]")
        raise typer.Exit(1)

    filtered_frequencies = {tag: count for tag, count in all_tag_frequencies.items()
                           if count >= min_frequency}

    if not filtered_frequencies:
        console.print(f"[red]No tags meet minimum frequency of {min_frequency}[/red]")
        console.print(f"[yellow]Try lowering --min-freq parameter[/yellow]")
        raise typer.Exit(1)

    tags_to_cluster = list(filtered_frequencies.keys())
    total_tags_before = len(all_tag_frequencies)

    console.print(f"[green]Loaded {len(tags_to_cluster)} tags with frequency >= {min_frequency}[/green]")
    console.print(f"[dim]Total unique tags: {total_tags_before}[/dim]\n")

    # Step 2: Compute embeddings
    console.print(f"[bold]Step 2:[/bold] Computing embeddings...")
    ollama_base_url = cfg["ollama"]["base_url"]
    embeddings = compute_tag_embeddings(tags_to_cluster, embed_model_name, ollama_base_url)
    console.print(f"[green]Embeddings computed: {embeddings.shape}[/green]\n")

    # Step 3: Cluster tags
    console.print(f"[bold]Step 3:[/bold] Clustering tags...")
    clusters = cluster_tags(
        tags_to_cluster,
        embeddings,
        filtered_frequencies,
        target_size,
        similarity_threshold
    )
    console.print()

    # Step 4: Generate ontology
    console.print(f"[bold]Step 4:[/bold] Generating ontology structure...")
    ontology = generate_ontology(
        clusters,
        filtered_frequencies,
        all_tag_frequencies,
        min_frequency,
        existing_registry
    )
    console.print(f"[green]Ontology generated with {len(ontology['canonical_tags'])} canonical tags[/green]\n")

    # Step 5: Display report
    display_ontology_report(clusters, filtered_frequencies, total_tags_before)

    # Step 6: Save ontology (if not dry-run)
    if dry_run:
        console.print("\n[yellow]DRY RUN - No changes saved[/yellow]")
        console.print("[dim]Run with --no-dry-run to save changes[/dim]")
    else:
        console.print("\n[bold]Saving ontology...[/bold]")

        # Save registry
        with open(registry_path, 'w', encoding='utf-8') as f:
            json.dump(ontology, f, indent=2, ensure_ascii=False)
        console.print(f"[green]✓ Saved registry to {registry_path}[/green]")

        # Invalidate embeddings cache
        if embeddings_cache_path.exists():
            embeddings_cache_path.unlink()
            console.print(f"[green]✓ Invalidated embeddings cache[/green]")

        # Save analysis report
        analysis_path = Path("ontology_analysis.json")
        analysis_data = {
            "timestamp": datetime.now().isoformat(),
            "parameters": {
                "min_frequency": min_frequency,
                "target_size": target_size,
                "similarity_threshold": similarity_threshold
            },
            "statistics": {
                "total_tags_before": total_tags_before,
                "total_tags_after": len(ontology['canonical_tags']),
                "reduction_percent": (1 - len(ontology['canonical_tags']) / total_tags_before) * 100,
                "aliases_created": len(ontology['aliases']),
                "blocked_count": len(ontology['blocked'])
            },
            "clusters": {rep: members for rep, members in sorted(
                clusters.items(),
                key=lambda x: sum(filtered_frequencies.get(t, 0) for t in x[1]),
                reverse=True
            )}
        }

        with open(analysis_path, 'w', encoding='utf-8') as f:
            json.dump(analysis_data, f, indent=2, ensure_ascii=False)
        console.print(f"[green]✓ Saved analysis to {analysis_path}[/green]")

        console.print("\n[bold green]Ontology build complete![/bold green]")


@app.command()
def restore(
    from_log_line: int = typer.Option(
        ...,
        "--from-log-line", "-l",
        help="Log line number to restore from"
    ),
    config: Path = typer.Option(
        Path("config.yaml"),
        "--config", "-c",
        help="Path to configuration file"
    )
):
    """Restore files from backup based on log entry."""
    console.print("[yellow]Restore functionality - to be implemented[/yellow]")
    # TODO: Implement restore logic
    # 1. Read curator_log.csv line N
    # 2. Find corresponding backup file
    # 3. Restore original content


def main():
    app()


if __name__ == "__main__":
    main()
