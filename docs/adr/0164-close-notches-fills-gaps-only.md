# 0164: `close_notches()` hands out only gap space

## Status

Accepted. Narrows ADR-0132 and ADR-0139.

## Context

Moving a flagged endpoint onto the other unit joins the moved vertices with straight edges. Where the other unit's boundary bends between two moved vertices, the new edge cuts across that bend, and the whole-file clean that follows hands the overlap to one side. On the World Bank ADM0 layer, South Africa took 14,127 m² of Namibia at an Orange River meander. A gap the moves enclose can also hold land one unit held alone, and merging it by border length can give that land to another unit (Niger admin3, 6.4 m²). With several pairs per unit, land a unit gave up in one pair could go to a neighbour in a later pair (Ukraine admin4).

## Decision

- Whether a unit held land alone is judged on the input geometry, never a geometry an earlier pair changed, and pairs run in a fixed order.
- After the moves, each of the pair loses any land that the other unit, or a neighbour in the window, holds or held and it didn't. Gap space both sides claim goes to the first unit of the pair.
- Land in an enclosed gap that one of the pair held alone goes back to that unit, land a third unit held stays open, and the rest merges into the unit sharing more of its border.
- A unit may still give up its own land to the gap, which keeps notches closing where both units step back from a pinch.
- A pair whose fix would still give either unit land another unit held alone is left as it was, with a warning, and its notch stays open.

## Consequences

On the 19 portolan layers where `main` gives a neighbour land or leaves a different number of notches open, plus the World Bank ADM0 layer, 215 notches were detected. The rule leaves 50 open, where `main` left 147, and gives no unit any of the 45,523 m² `main` handed to neighbours. A notch that closes only by taking a neighbour's land stays open as a `notch` row (Uganda admin2 to admin4, 0.2 m²). Land a unit gives up to the gap is left for the later clean or Voronoi step, as with Romania's 1,337 m² on the World Bank layer. Closing notches on Ukraine admin4 takes 36 s instead of 26 s.
