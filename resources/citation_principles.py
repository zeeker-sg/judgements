"""Stub resource for the citation_principles table — real rows come from judgments.py.

The table is filled by Phase 4 inside ``judgments.fetch_data``: 4a imports
the SG-LegalCite benchmark (``legalcite.py``) and 4b extracts the same
fields for later judgments (``principles.py``). Both write with raw
``INSERT OR IGNORE`` so a judgment's rows land in the same transaction as
its ``principles_extracted_at`` mark.

This file exists for the same reason as ``judgments_fragments.py``: zeeker
treats every ``[resource.X]`` section in zeeker.toml as a buildable
resource and fails the build when ``resources/X.py`` is missing, and the
``[resource.citation_principles]`` section must stay because it carries the
table's description, column descriptions, facets and FTS fields.

It must come after ``[resource.judgments]`` in zeeker.toml so that, in a
build that sets up FTS, the table already exists when its turn comes.
"""

from typing import Any, Dict, List, Optional

from sqlite_utils.db import Table


def fetch_data(existing_table: Optional[Table]) -> List[Dict[str, Any]]:
    """No-op: citation_principles rows are written by judgments.py Phase 4."""
    return []
