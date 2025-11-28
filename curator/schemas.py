"""
Pydantic models for configuration and LLM output validation.
"""
from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime


class LLMOutput(BaseModel):
    """Schema for validating LLM JSON output."""

    tags: list[str] = Field(
        ...,
        min_length=1,
        max_length=10,
        description="List of relevant tags for the note"
    )
    category: Optional[str] = Field(
        default=None,
        description="Category classification"
    )
    summary: str = Field(
        ...,
        min_length=10,
        max_length=300,
        description="One-sentence summary of the note"
    )

    @field_validator('tags', mode='before')
    @classmethod
    def normalize_tags(cls, v):
        """Ensure tags is a list of strings."""
        if isinstance(v, str):
            return [v]
        return [str(tag).strip() for tag in v if tag]

    @field_validator('summary', mode='before')
    @classmethod
    def clean_summary(cls, v):
        """Remove excessive whitespace from summary."""
        if isinstance(v, str):
            return ' '.join(v.split())
        return v


class TagRegistryEntry(BaseModel):
    """Metadata for a canonical tag."""
    created_at: datetime
    source: str = Field(pattern=r'^(manual|llm|migration)$')
    description: Optional[str] = None


class CurationLogEntry(BaseModel):
    """Single entry in curator_log.csv."""
    timestamp: datetime
    file_path: str
    action: str  # "curated" | "skipped" | "error"
    old_tags: list[str]
    new_tags: list[str]
    old_category: Optional[str]
    new_category: Optional[str]
    summary_added: bool
    error_message: Optional[str] = None
