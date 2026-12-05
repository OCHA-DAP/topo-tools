"""Pure literals for the package-lines pipeline."""

# Grid cell size, in degrees, that boundaries are clipped to before noding.
TILE_DEG = 1.0
# Tiles overlap by this much so a line cut at a tile edge still meets its node.
TILE_MARGIN_DEG = 0.00001
# Half-length, in degrees, of the chord that measures a line's local direction.
TANGENT_STEP_DEG = 0.000001
# Points along each line that vote on which way it runs.
SIDE_SAMPLES = 7
