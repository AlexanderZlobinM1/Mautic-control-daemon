import json

import pytest

from mcd_agent.mautic_patch_facts import PatchFactsError, digest, migration_state

TARGET = "Fixture\\Migrations\\Version20211209022550"
OTHER = "Other\\Migrations\\Version20160101000000"
LITERAL = OTHER.replace("\\", "\\\\")


@pytest.mark.parametrize("values", [[TARGET, LITERAL], [LITERAL, TARGET]])
def test_positive_raw_presence_leaves_unrelated_literals_uninterpreted(values):
    before = list(values); raw_hash = digest(sorted(values))
    assert migration_state(values, TARGET) == ("executed", 1)
    assert values == before and digest(sorted(values)) == raw_hash
    assert LITERAL in values and OTHER not in values


def test_absent_target_with_unrelated_strict_literal_is_pending_without_decoding():
    values = [LITERAL]
    before = digest(values)
    assert migration_state(values, TARGET) == ("pending", 0)
    assert values == [LITERAL] and digest(values) == before


@pytest.mark.parametrize("alias", [TARGET.replace("\\", "\\\\"),
    TARGET.lower().replace("\\", "\\\\"), "Different\\\\Namespace\\\\Version20211209022550",
    "Version20211209022550", "20211209022550"])
@pytest.mark.parametrize("present", [False, True])
def test_any_target_alias_blocks_even_raw_exact_presence(alias, present):
    with pytest.raises(PatchFactsError, match="alias_ambiguous"):
        migration_state(([TARGET] if present else []) + [alias], TARGET)


@pytest.mark.parametrize("rows", [[OTHER, LITERAL], [LITERAL, OTHER],
    [OTHER.lower(), LITERAL], [LITERAL, OTHER.lower()]])
@pytest.mark.parametrize("reverse", [False, True])
def test_unrelated_logical_collisions_preserve_target_state_and_raw_hash(rows, reverse):
    second = "More\\Migrations\\Version20170101000000"
    history = [TARGET, *rows, second, second.replace("\\", "\\\\")]
    history += [f"History\\Migrations\\Version{number:014d}" for number in range(115)]
    values = list(reversed(history)) if reverse else history
    before = list(values); raw_hash = digest(sorted(values))
    assert len(values) == 120
    assert migration_state(values, TARGET) == ("executed", 1)
    assert values == before and digest(sorted(values)) == raw_hash
    pending = [value for value in values if value != TARGET]
    pending_hash = digest(sorted(pending))
    assert migration_state(pending, TARGET) == ("pending", 0)
    assert digest(sorted(pending)) == pending_hash


@pytest.mark.parametrize("rows", [[LITERAL, LITERAL], [OTHER, OTHER], [TARGET, TARGET]])
def test_raw_duplicates_are_never_deduplicated(rows):
    with pytest.raises(PatchFactsError, match="ambiguous|cardinality_unknown") as error:
        migration_state([TARGET, *rows], TARGET)
    diagnostic = json.loads(str(error.value).split(";diagnostic=", 1)[1])
    assert diagnostic["raw_dup"] >= 1


@pytest.mark.parametrize("invalid", [None, b"bytes", "", "\udcff", "BareUnrelatedClass",
    "\\" + LITERAL, LITERAL + "\\", "Other\\Migrations\\\\Version20160101000000",
    OTHER.replace("\\", "\\\\\\"), OTHER.replace("\\", "\\\\\\\\"),
    "Other\\\\Bad-Name\\\\Version20160101000000", "Other\\\\\\\\Migrations\\\\Version20160101000000"])
def test_unsafe_or_nonuniform_history_still_blocks_positive_target(invalid):
    with pytest.raises(PatchFactsError, match="encoding_unknown"):
        migration_state([TARGET, invalid], TARGET)


def test_relevance_counts_distinguish_category_count_from_duplicate_count():
    second = "More\\\\Migrations\\\\Version20170101000000"
    with pytest.raises(PatchFactsError) as error:
        migration_state([LITERAL, second, LITERAL], TARGET)
    diagnostic = json.loads(str(error.value).split(";diagnostic=", 1)[1])
    assert diagnostic["same"] == diagnostic["literal"] == 3
    assert diagnostic["raw_dup"] == diagnostic["logical_dup"] == 1
    assert diagnostic["alias"] == 0
    assert len(str(error.value).encode()) <= 512
