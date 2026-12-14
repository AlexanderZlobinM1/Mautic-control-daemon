# Migration identity observations

MCD observes the complete bounded history through the existing read-only facts
provider. Doctrine `Version::equals` compares stored version strings exactly:
https://github.com/doctrine/migrations/blob/3.9.x/src/Version/Version.php.

An exact target row proves executed; its absence proves pending only after
validating every captured row. Valid namespace literals with doubled separators
are not decoded or normalized into execution identities. Their validated tokens
may exclude an unrelated target. They must not block a pending target merely
because unrelated history contains such a literal.

A target basename/namespace/case/timestamp alias still blocks both pending and
executed claims. Unknown syntax, invalid calendars, non-string or oversized rows,
raw duplicates and incomplete capture still fail closed. Source values and their
observation hash remain unchanged. No migration history is rewritten.

Regression covers the original shape: 118 FQCN rows plus two unrelated doubled
separator rows, both a pending and an executed target, and target-alias negatives.
The patch still has to pass its independent source, database and migration gates.
