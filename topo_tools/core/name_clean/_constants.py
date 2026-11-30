"""Pure literals for name-clean."""

# Kinds whose `suggested` value name-clean applies; every other kind stays open.
FIXED_KINDS = (
    "whitespace",
    "invisible-character",
    "unnormalized-unicode",
    "encoding-artifact",
    "all-capitals",
)
