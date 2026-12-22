"""Turn a selected candidate into a :class:`~gazzetta.models.Explanation`."""

from __future__ import annotations

from gazzetta.models import Explanation
from gazzetta.profile import SourceAffinity
from gazzetta.ranking.scoring import Candidate


def explain(candidate: Candidate, affinity: SourceAffinity, *, exploration: bool) -> Explanation:
    """Explain a pick: the closest thing the owner saved or wrote, and the track record of its feed."""
    nearest = candidate.nearest
    return Explanation(
        similar_title=nearest.title if nearest else None,
        similar_url=nearest.url if nearest else None,
        similar_date=nearest.created_at.date() if nearest else None,
        similar_source=nearest.source if nearest else None,
        similarity=round(candidate.nearest_similarity, 3) if candidate.nearest_similarity is not None else None,
        feed_saved_count=int(affinity.saved_counts.get(candidate.item.feed_id, 0)),
        exploration=exploration,
        boosts=candidate.boosts,
    )
