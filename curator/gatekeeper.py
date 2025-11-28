"""
Tag Governance System - The Gatekeeper.

Responsible for:
1. Normalizing tag strings
2. Resolving aliases
3. Fuzzy matching against canonical tags
4. Semantic matching using embeddings
5. Blocking unwanted tags
6. Proposing new tags for human review
"""
import re
import pickle
from pathlib import Path
from datetime import datetime
from typing import Optional

from rapidfuzz import fuzz, process
from sentence_transformers import SentenceTransformer
import numpy as np


class TagGatekeeper:
    """
    Maintains tag hygiene by enforcing a controlled vocabulary.
    """

    def __init__(
        self,
        registry_path: Path,
        config: dict,
        embeddings_cache_path: Optional[Path] = None
    ):
        self.registry_path = registry_path
        self.config = config
        self.embeddings_cache_path = embeddings_cache_path

        # Load registry
        self.registry = self._load_registry()

        # Extract for quick lookup
        self.canonical_tags = set(self.registry.get("canonical_tags", []))
        self.aliases = self.registry.get("aliases", {})
        self.blocked = set(self.registry.get("blocked", []))

        # Thresholds from config
        self.fuzzy_threshold = config.get("fuzzy_threshold", 0.90)
        self.semantic_threshold = config.get("semantic_threshold", 0.85)
        self.auto_accept = config.get("auto_accept_new_tags", False)
        self.blocked_patterns = config.get("blocked_patterns", [])

        # Embedding model (lazy load)
        self._embed_model = None
        self._tag_embeddings = None

    def _load_registry(self) -> dict:
        """Load tag registry from JSON file."""
        import json
        if self.registry_path.exists():
            with open(self.registry_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        return {"canonical_tags": [], "aliases": {}, "blocked": [], "metadata": {}}

    def _save_registry(self):
        """Persist registry back to JSON file."""
        import json
        # Ensure canonical_tags is a sorted list for cleaner diffs
        self.registry["canonical_tags"] = sorted(list(self.canonical_tags))
        with open(self.registry_path, 'w', encoding='utf-8') as f:
            json.dump(self.registry, f, indent=2, ensure_ascii=False)

    @staticmethod
    def normalize(tag: str) -> str:
        """
        Normalize a tag string:
        - lowercase
        - strip whitespace
        - replace spaces/slashes with hyphens
        - remove special characters except hyphens
        - collapse multiple hyphens
        """
        tag = tag.lower().strip()
        tag = re.sub(r'[\s/\\]+', '-', tag)
        tag = re.sub(r'[^a-z0-9\-]', '', tag)
        tag = re.sub(r'-+', '-', tag)
        tag = tag.strip('-')
        return tag

    def _is_blocked(self, tag: str) -> bool:
        """Check if tag should be blocked."""
        if tag in self.blocked:
            return True
        for pattern in self.blocked_patterns:
            if pattern.lower() in tag:
                return True
        return False

    def _get_embed_model(self):
        """Lazy load embedding model."""
        if self._embed_model is None:
            # Use sentence-transformers for local embedding
            self._embed_model = SentenceTransformer(
                'nomic-ai/nomic-embed-text-v1.5',
                trust_remote_code=True
            )
        return self._embed_model

    def _get_tag_embeddings(self) -> dict[str, np.ndarray]:
        """
        Get embeddings for all canonical tags.
        Uses cache if available.
        """
        if self._tag_embeddings is not None:
            return self._tag_embeddings

        # Try loading from cache
        if (self.embeddings_cache_path and
            self.embeddings_cache_path.exists()):
            with open(self.embeddings_cache_path, 'rb') as f:
                cached = pickle.load(f)
                # Verify cache is still valid
                if set(cached.keys()) == self.canonical_tags:
                    self._tag_embeddings = cached
                    return self._tag_embeddings

        # Compute embeddings
        model = self._get_embed_model()
        tags_list = list(self.canonical_tags)

        if not tags_list:
            self._tag_embeddings = {}
            return self._tag_embeddings

        embeddings = model.encode(
            tags_list,
            convert_to_numpy=True,
            show_progress_bar=False
        )

        self._tag_embeddings = {
            tag: emb for tag, emb in zip(tags_list, embeddings)
        }

        # Save to cache
        if self.embeddings_cache_path:
            with open(self.embeddings_cache_path, 'wb') as f:
                pickle.dump(self._tag_embeddings, f)

        return self._tag_embeddings

    def _semantic_match(self, tag: str) -> Optional[tuple[str, float]]:
        """
        Find semantically similar canonical tag.
        Returns (canonical_tag, similarity_score) or None.
        """
        tag_embeddings = self._get_tag_embeddings()
        if not tag_embeddings:
            return None

        model = self._get_embed_model()
        query_emb = model.encode([tag], convert_to_numpy=True)[0]

        best_match = None
        best_score = 0.0

        for canonical, emb in tag_embeddings.items():
            # Cosine similarity
            similarity = np.dot(query_emb, emb) / (
                np.linalg.norm(query_emb) * np.linalg.norm(emb)
            )
            if similarity > best_score:
                best_score = similarity
                best_match = canonical

        if best_score >= self.semantic_threshold:
            return (best_match, best_score)
        return None

    def resolve_tag(self, raw_tag: str) -> tuple[Optional[str], str]:
        """
        Resolve a single tag through the gatekeeper pipeline.

        Returns:
            (resolved_tag, resolution_type)

            resolved_tag: The canonical tag to use, or None if blocked/rejected
            resolution_type: One of:
                - "blocked": Tag was blocked
                - "alias": Resolved via alias mapping
                - "exact": Exact match in canonical
                - "fuzzy": Matched via fuzzy string matching
                - "semantic": Matched via embedding similarity
                - "new_auto": New tag auto-accepted
                - "new_pending": New tag pending human review
        """
        # Step 1: Normalize
        normalized = self.normalize(raw_tag)

        if not normalized:
            return (None, "blocked")

        # Step 2: Check blocked
        if self._is_blocked(normalized):
            return (None, "blocked")

        # Step 3: Check aliases (both key and normalized key)
        if normalized in self.aliases:
            return (self.aliases[normalized], "alias")

        # Also check if raw tag (before normalization) is an alias
        raw_lower = raw_tag.lower().strip()
        if raw_lower in self.aliases:
            return (self.aliases[raw_lower], "alias")

        # Step 4: Exact match in canonical
        if normalized in self.canonical_tags:
            return (normalized, "exact")

        # Step 5: Fuzzy match
        if self.canonical_tags:
            match_result = process.extractOne(
                normalized,
                list(self.canonical_tags),
                scorer=fuzz.ratio
            )
            if match_result and match_result[1] >= self.fuzzy_threshold * 100:
                return (match_result[0], "fuzzy")

        # Step 6: Semantic match
        semantic_result = self._semantic_match(normalized)
        if semantic_result:
            return (semantic_result[0], "semantic")

        # Step 7: No match - handle new tag
        if self.auto_accept:
            self._add_canonical_tag(normalized, source="llm")
            return (normalized, "new_auto")
        else:
            return (normalized, "new_pending")

    def _add_canonical_tag(self, tag: str, source: str = "llm"):
        """Add a new canonical tag to the registry."""
        self.canonical_tags.add(tag)
        self.registry["metadata"][tag] = {
            "created_at": datetime.now().isoformat(),
            "source": source,
            "description": None
        }
        # Invalidate embedding cache
        self._tag_embeddings = None
        self._save_registry()

    def process_tags(
        self,
        raw_tags: list[str]
    ) -> tuple[list[str], list[dict]]:
        """
        Process a list of tags from LLM output.

        Returns:
            (accepted_tags, pending_tags)

            accepted_tags: List of canonical tags to write to frontmatter
            pending_tags: List of dicts with info about tags needing review
        """
        accepted = []
        pending = []
        seen = set()  # Avoid duplicates

        for raw_tag in raw_tags:
            resolved, resolution_type = self.resolve_tag(raw_tag)

            if resolved is None:
                continue  # Blocked

            if resolved in seen:
                continue  # Duplicate

            seen.add(resolved)

            if resolution_type == "new_pending":
                pending.append({
                    "proposed_tag": resolved,
                    "original_input": raw_tag,
                    "resolution": resolution_type
                })
            else:
                accepted.append(resolved)

        return (sorted(accepted), pending)
