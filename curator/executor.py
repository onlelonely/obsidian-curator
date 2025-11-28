"""
File Operations Module - The Executor.

Responsible for:
1. Scanning vault for markdown files
2. Reading frontmatter safely
3. Writing updated frontmatter
4. Managing backups
5. Logging all changes
"""
import csv
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Iterator

import frontmatter


class FileExecutor:
    """
    Handles all file operations for the curator.
    """

    def __init__(self, config: dict):
        self.vault_path = Path(config["vault"]["path"])
        self.include_ext = config["vault"].get("include_extensions", [".md"])
        self.exclude_dirs = set(config["vault"].get("exclude_dirs", []))

        # Frontmatter config
        fm_config = config.get("frontmatter", {})
        self.tags_field = fm_config.get("tags_field", "tags")
        self.category_field = fm_config.get("category_field", "category")
        self.summary_field = fm_config.get("summary_field", "summary")
        self.status_field = fm_config.get("status_field", "curator_status")

        self.merge_tags = fm_config.get("merge_existing_tags", True)
        self.overwrite_summary = fm_config.get("overwrite_summary", False)
        self.overwrite_category = fm_config.get("overwrite_category", False)
        self.sort_tags = fm_config.get("sort_tags_on_write", True)

        self.skip_statuses = set(fm_config.get("skip_if_status", []))
        self.status_after = fm_config.get("status_after_curate", "curated")

        # Backup config
        backup_config = config.get("backup", {})
        self.backup_enabled = backup_config.get("enabled", True)
        self.backup_dir = self.vault_path / backup_config.get("dir", ".backup")
        self.max_backups = backup_config.get("max_backups_per_file", 3)

        # Logging config
        log_config = config.get("logging", {})
        self.log_file = Path(log_config.get("log_file", "curator_log.csv"))
        self.proposed_tags_file = Path(log_config.get("proposed_tags_file", "new_tags_proposed.csv"))

        # Processing config
        proc_config = config.get("processing", {})
        self.max_files = proc_config.get("max_files_per_run", 50)
        self.selection_mode = proc_config.get("selection_mode", "all")
        self.modified_days = proc_config.get("modified_since_days", 30)
        self.dry_run = proc_config.get("dry_run", True)

    def _should_exclude(self, path: Path) -> bool:
        """Check if path should be excluded."""
        for part in path.parts:
            if part in self.exclude_dirs:
                return True
            if part.startswith('.'):
                return True
        return False

    def scan_files(self) -> Iterator[Path]:
        """
        Yield markdown files to process.
        Respects exclusions and selection mode.
        """
        all_files = []

        for ext in self.include_ext:
            for file_path in self.vault_path.rglob(f"*{ext}"):
                rel_path = file_path.relative_to(self.vault_path)
                if not self._should_exclude(rel_path):
                    all_files.append(file_path)

        # Apply selection mode
        if self.selection_mode == "modified":
            cutoff = datetime.now() - timedelta(days=self.modified_days)
            all_files = [
                f for f in all_files
                if datetime.fromtimestamp(f.stat().st_mtime) > cutoff
            ]
            # Sort by modification time (newest first)
            all_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)

        elif self.selection_mode == "random":
            import random
            random.shuffle(all_files)

        # Apply limit
        for file_path in all_files[:self.max_files]:
            yield file_path

    def read_note(self, file_path: Path) -> tuple[frontmatter.Post, str]:
        """
        Read a note file and return frontmatter post object.
        Returns (post, raw_content)
        """
        with open(file_path, 'r', encoding='utf-8') as f:
            post = frontmatter.load(f)

        return post, post.content

    def should_skip(self, post: frontmatter.Post) -> bool:
        """Check if file should be skipped based on status."""
        status = post.metadata.get(self.status_field)
        return status in self.skip_statuses

    def get_existing_tags(self, post: frontmatter.Post) -> list[str]:
        """Extract existing tags from frontmatter."""
        tags = post.metadata.get(self.tags_field, [])
        if isinstance(tags, str):
            return [tags]
        return list(tags) if tags else []

    def get_existing_category(self, post: frontmatter.Post) -> Optional[str]:
        """Extract existing category from frontmatter."""
        return post.metadata.get(self.category_field)

    def get_existing_summary(self, post: frontmatter.Post) -> Optional[str]:
        """Extract existing summary from frontmatter."""
        return post.metadata.get(self.summary_field)

    def _create_backup(self, file_path: Path):
        """Create backup of file before modification."""
        if not self.backup_enabled:
            return

        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # Create timestamped backup filename
        rel_path = file_path.relative_to(self.vault_path)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_name = f"{rel_path.stem}_{timestamp}{rel_path.suffix}"

        # Preserve directory structure in backup
        backup_subdir = self.backup_dir / rel_path.parent
        backup_subdir.mkdir(parents=True, exist_ok=True)

        backup_path = backup_subdir / backup_name
        shutil.copy2(file_path, backup_path)

        # Rotate old backups
        self._rotate_backups(backup_subdir, rel_path.stem, rel_path.suffix)

    def _rotate_backups(self, backup_dir: Path, stem: str, suffix: str):
        """Keep only the N most recent backups for a file."""
        pattern = f"{stem}_*{suffix}"
        backups = sorted(
            backup_dir.glob(pattern),
            key=lambda f: f.stat().st_mtime,
            reverse=True
        )

        for old_backup in backups[self.max_backups:]:
            old_backup.unlink()

    def update_frontmatter(
        self,
        file_path: Path,
        post: frontmatter.Post,
        new_tags: list[str],
        new_category: Optional[str],
        new_summary: Optional[str]
    ):
        """
        Update frontmatter with new values.
        Respects merge/overwrite settings.
        """
        if self.dry_run:
            return  # Don't actually write

        # Backup first
        self._create_backup(file_path)

        # Handle tags
        if self.merge_tags:
            existing = set(self.get_existing_tags(post))
            merged = existing.union(set(new_tags))
            final_tags = sorted(merged) if self.sort_tags else list(merged)
        else:
            final_tags = sorted(new_tags) if self.sort_tags else new_tags

        post.metadata[self.tags_field] = final_tags

        # Handle category
        existing_cat = self.get_existing_category(post)
        if new_category and (self.overwrite_category or not existing_cat):
            post.metadata[self.category_field] = new_category

        # Handle summary
        existing_sum = self.get_existing_summary(post)
        if new_summary and (self.overwrite_summary or not existing_sum):
            post.metadata[self.summary_field] = new_summary

        # Set status
        if self.status_after:
            post.metadata[self.status_field] = self.status_after

        # Write back
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(frontmatter.dumps(post))

    def log_change(
        self,
        file_path: Path,
        action: str,
        old_tags: list[str],
        new_tags: list[str],
        old_category: Optional[str],
        new_category: Optional[str],
        summary_added: bool,
        error_message: Optional[str] = None
    ):
        """Append entry to curator log."""
        file_exists = self.log_file.exists()

        with open(self.log_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)

            if not file_exists:
                writer.writerow([
                    "timestamp", "file_path", "action",
                    "old_tags", "new_tags",
                    "old_category", "new_category",
                    "summary_added", "error_message"
                ])

            rel_path = file_path.relative_to(self.vault_path)
            writer.writerow([
                datetime.now().isoformat(),
                str(rel_path),
                action,
                "|".join(old_tags),
                "|".join(new_tags),
                old_category or "",
                new_category or "",
                summary_added,
                error_message or ""
            ])

    def log_proposed_tag(
        self,
        proposed_tag: str,
        original_input: str,
        example_file: Path
    ):
        """Log a tag that needs human review."""
        file_exists = self.proposed_tags_file.exists()

        with open(self.proposed_tags_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)

            if not file_exists:
                writer.writerow([
                    "proposed_tag", "original_input",
                    "example_file", "first_seen_at"
                ])

            rel_path = example_file.relative_to(self.vault_path)
            writer.writerow([
                proposed_tag,
                original_input,
                str(rel_path),
                datetime.now().isoformat()
            ])
