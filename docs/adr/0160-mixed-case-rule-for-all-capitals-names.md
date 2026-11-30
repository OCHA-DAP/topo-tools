# 0160: Mixed-case rule for all-capitals names

## Status

Accepted.

## Context

Some COD-AB levels are written entirely in capitals: TCD admin1 (all 23 names) and COL admin3 (31,874 of 31,880 rows). `case-outlier` flags capitals only where at least 90% of a column is mixed case, so neither was reported, and `name-clean` left case for review. Capitalising every word gets most names right but misses the small linking words that publishers write in lower case. The same token is a particle in one language and a full word in another: `la`, `da` and `du` are lower case in Haiti, Mexico and Mozambique and capitalised syllables in Myanmar and Thailand. `el` and `al` are lower case in Spanish and capitalised in Arabic transliterations (`Oum El Bouaghi`). An apostrophe after a word is part of the word in Guarani and Ukrainian (`Ka'aguy`, `В'язове`) and an elision in French (`N'Djamena`, `de l'Artibonite`).

## Decision

`name-detect` reports an all-capitals name as `all-capitals` with `name_title(name)` as `suggested`, and `name-clean` applies it. `name_title()` capitalises every word, keeps Roman numerals, lowercases `de`, `del`, `y`, `of`, `and` and `à` inside a name, and lowercases an article (`la`, `las`, `los`, `lo`, `el`, `le`, `les`) only right after one of those, as in `San José de la Montaña`. Elsewhere an article keeps its capital, as in `Barh El Gazel`. The rules were chosen by writing each of the 231,914 distinct mixed-case names in portolan in capitals and counting exact matches back to the original. Capitalising every word scores 97.57%. The chosen rule scores 98.47%. Each of 21 other candidate particles was added on its own: only `à` raised the score without lowering any country's. `la` gains 66 names in Paraguay and loses 69 in Myanmar, and `el` loses 162 in Tunisia. Learning lower-case words from a layer's own mixed-case names added 0.24 points and needs mixed names in the same layer, which TCD admin1 lacks.

## Consequences

A layer written in capitals gets a single mixed-case fix that matches the publisher's own mixed-case levels: TCD's admin2 writes `Barh El Gazel Sud`, and COL's admin2 writes `San Pedro de los Milagros`. Paraguay's 94 all-capitals names that also appear in mixed case under the same code all match that spelling. An acronym inside a capitals name (`RURAL LLG`) becomes `Rural Llg`. Haitian `du`, `des` and `ou`, Portuguese `da` and `do`, and Filipino hyphen suffixes (`Buyu-an`) stay capitalised. The rule is DuckDB SQL using built-in functions only, so the same macro runs in DuckDB-WASM.
