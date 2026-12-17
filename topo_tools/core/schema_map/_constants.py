"""Confidence tier labels embedded in an unresolved mapping's note text."""

# Landed at a hierarchy level but embedding/bracket didn't clearly resolve it.
CONFIDENCE_AMBIGUOUS = "ambiguous"

# A confirmed coarser (superset) grouping over a resolved level, not itself
# one of the discovered levels.
CONFIDENCE_SUPPLEMENTAL = "supplemental"

# A column carrying one level's naming anchor and one value per unit of it.
CONFIDENCE_ATTRIBUTE = "attribute"
