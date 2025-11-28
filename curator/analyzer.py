"""
LLM Processing Module - The Analyzer.

Responsible for:
1. Preparing note content for LLM
2. Constructing the prompt
3. Calling Ollama API
4. Parsing and validating JSON response
5. Retry logic for malformed outputs
"""
import json
import re
import time
from typing import Optional

import requests
from pydantic import ValidationError

from .schemas import LLMOutput


# The prompt template - critical for good output
CURATOR_PROMPT = '''You are an Obsidian note curator. Analyze the following note and output ONLY a JSON object.

## Available Tags
These are approved tags from the knowledge base. **STRONGLY PREFER using these tags** instead of creating new ones:
{existing_tags}

## Your Task
1. **tags**: Select 3-5 tags that capture the main topics.
   - **MUST prioritize using tags from the Available Tags list above**
   - Only suggest new tags if NONE of the available tags fit
   - Use BROAD, GENERAL tags (e.g., "genomics", "machine-learning")
   - AVOID overly specific tags (e.g., "alphafold2", "deseq2")

   Good examples:
   - rnaseq, differential-expression, statistics
   - gwas, genetics, data-analysis

   Bad examples (too specific):
   - alphafold2 (use: "bioinformatics" or existing broader tag)
   - deseq2 (use: "differential-expression" or "rnaseq")

2. **category**: Classify into one of: {categories}
   - Only provide if you're confident. Use null if unsure.

3. **summary**: Write ONE sentence (max 200 chars) summarizing what this note is about.

## Output Format
Respond with ONLY valid JSON, no markdown, no explanation:
{{"tags": ["tag1", "tag2", "tag3"], "category": "Category", "summary": "One sentence summary."}}

## Note Content
---
{content}
---

JSON Output:'''


class LLMAnalyzer:
    """
    Handles LLM interaction for note analysis.
    """

    def __init__(self, config: dict):
        self.base_url = config.get("base_url", "http://localhost:11434")
        self.model = config.get("llm_model", "qwen3:14b")
        self.timeout = config.get("timeout_seconds", 120)
        self.max_retries = config.get("max_retries", 3)
        self.retry_delay = config.get("retry_delay_seconds", 2)
        self.temperature = config.get("temperature", 0.3)

        # Content truncation settings
        self.max_input_chars = config.get("max_input_chars", 12000)
        self.truncate_head = config.get("truncate_head_chars", 5000)
        self.truncate_tail = config.get("truncate_tail_chars", 5000)

        # Valid categories for prompt
        self.allowed_categories = config.get("allowed_categories", [])

    def _truncate_content(self, content: str) -> str:
        """
        Truncate long content, keeping head and tail for context.
        This preserves the title/intro and conclusion.
        """
        if len(content) <= self.max_input_chars:
            return content

        head = content[:self.truncate_head]
        tail = content[-self.truncate_tail:]

        truncated_chars = len(content) - self.truncate_head - self.truncate_tail
        separator = f"\n\n[... {truncated_chars} characters truncated ...]\n\n"

        return head + separator + tail

    def _get_existing_tags(self, registry_path: 'Path') -> str:
        """Load canonical tags from registry and format for prompt."""
        if not registry_path or not registry_path.exists():
            return "(No existing tags yet)"

        try:
            with open(registry_path, 'r', encoding='utf-8') as f:
                registry = json.load(f)

            canonical_tags = registry.get("canonical_tags", [])

            if not canonical_tags:
                return "(No existing tags yet)"

            # Format as comma-separated list
            return ", ".join(sorted(canonical_tags))
        except Exception as e:
            return f"(Error loading tags: {e})"

    def _build_prompt(self, content: str, existing_tags: str = None) -> str:
        """Build the prompt for LLM."""
        truncated = self._truncate_content(content)
        categories_str = ", ".join(self.allowed_categories) if self.allowed_categories else "Atlas, Calendar, Efforts, Resources, Archive"

        if existing_tags is None:
            existing_tags = "(No existing tags)"

        return CURATOR_PROMPT.format(
            existing_tags=existing_tags,
            categories=categories_str,
            content=truncated
        )

    def _extract_json(self, text: str) -> Optional[dict]:
        """
        Extract JSON from LLM response, handling various edge cases.
        """
        # Remove markdown code blocks if present
        text = re.sub(r'```json\s*', '', text)
        text = re.sub(r'```\s*', '', text)
        text = text.strip()

        # Try direct parse
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try to find JSON object in text
        json_match = re.search(r'\{[^{}]*\}', text, re.DOTALL)
        if json_match:
            try:
                return json.loads(json_match.group())
            except json.JSONDecodeError:
                pass

        # Try to find JSON with nested objects
        json_match = re.search(r'\{.*\}', text, re.DOTALL)
        if json_match:
            try:
                return json.loads(json_match.group())
            except json.JSONDecodeError:
                pass

        return None

    def _call_ollama(self, prompt: str) -> str:
        """Make API call to Ollama."""
        url = f"{self.base_url}/api/generate"

        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": self.temperature,
                "num_predict": 2000,  # Increased for complete JSON output
            }
        }

        response = requests.post(
            url,
            json=payload,
            timeout=self.timeout
        )
        response.raise_for_status()

        return response.json().get("response", "")

    def analyze(
        self,
        content: str,
        registry_path: 'Path' = None
    ) -> tuple[Optional[LLMOutput], Optional[str]]:
        """
        Analyze note content and return structured output.

        Args:
            content: The note content to analyze
            registry_path: Path to tags_registry.json (optional)

        Returns:
            (LLMOutput or None, error_message or None)
        """
        existing_tags = None
        if registry_path:
            existing_tags = self._get_existing_tags(registry_path)

        prompt = self._build_prompt(content, existing_tags)

        last_error = None

        for attempt in range(self.max_retries):
            try:
                raw_response = self._call_ollama(prompt)

                # Extract JSON
                json_data = self._extract_json(raw_response)
                if json_data is None:
                    last_error = f"Could not extract JSON from response: {raw_response[:200]}"
                    continue

                # Validate with Pydantic
                result = LLMOutput(**json_data)
                return (result, None)

            except requests.RequestException as e:
                last_error = f"Ollama API error: {str(e)}"
            except ValidationError as e:
                last_error = f"Validation error: {str(e)}"
            except Exception as e:
                last_error = f"Unexpected error: {str(e)}"

            if attempt < self.max_retries - 1:
                time.sleep(self.retry_delay)

        return (None, last_error)
