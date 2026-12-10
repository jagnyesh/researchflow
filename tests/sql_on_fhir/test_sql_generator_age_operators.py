"""#404: an age criterion keeps its boundary: inclusive phrasings give >= or <=.

Before #404 the parser knew only > and <, so "65 or older" emitted no age
predicate and ">= 65" became > 65, dropping patients who are exactly 65.
"""

import re

import pytest

from app.utils.sql_generator import SQLGenerator
from tests.fixtures import RequirementsBuilder as RB

_AGE_COMPARISON = re.compile(r"AGE\(CURRENT_DATE, p\.birth_date::date\)\) (>=|<=|>|<|=) :(\w+)")


def _age_predicate(details):
    age = RB.build_demographic(details, term="age", details=details)
    sql, params = SQLGenerator(use_materialized_views=True).generate_phenotype_sql(
        RB.build_requirements(inclusion=[age, RB.build_condition("hypertension")]),
        count_only=True,
    )
    found = _AGE_COMPARISON.findall(sql)
    assert len(found) == 1, f"expected one age comparison; sql=\n{sql}"
    op, name = found[0]
    return op, params[name], sql


@pytest.mark.parametrize(
    "details",
    ["65 or older", "at least 65", ">= 65", "65 or over", "greater than or equal to 65"],
)
def test_an_inclusive_lower_bound_keeps_the_boundary_age(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == (">=", 65)


@pytest.mark.parametrize(
    "details",
    ["50 or younger", "at most 50", "<= 50", "50 or under", "less than or equal to 50"],
)
def test_an_inclusive_upper_bound_keeps_the_boundary_age(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == ("<=", 50)


@pytest.mark.parametrize(
    "details", ["over 65", "older than 65", "> 65", "senior over 65", "for older than 65"]
)
def test_an_exclusive_lower_bound_stays_strict(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == (">", 65)


@pytest.mark.parametrize("details", ["under 50", "younger than 50", "< 50", "minor under 50"])
def test_an_exclusive_upper_bound_stays_strict(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == ("<", 50)


# ADR 0035: the living-only filter follows the age predicate the generator emits.
@pytest.mark.parametrize("details", ["65 or older", "at least 65", "50 or younger", "at most 50"])
def test_a_newly_parsed_age_brings_the_living_filter(details):
    _, _, sql = _age_predicate(details)

    assert sql.count("p.deceased IS NOT TRUE") == 1, sql


# #431 (ADR 0043): "65 and over" built > 65, dropping every patient who is exactly 65.
@pytest.mark.parametrize(
    "details", ["65 and over", "65 and above", "65 and older", "65 and up", "65 years and over"]
)
def test_a_trailing_and_lower_bound_keeps_the_boundary_age(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == (">=", 65)


# "18 and under" built < 18.
@pytest.mark.parametrize("details", ["18 and under", "18 and below", "18 and younger"])
def test_a_trailing_and_upper_bound_keeps_the_boundary_age(details):
    op, value, _ = _age_predicate(details)

    assert (op, value) == ("<=", 18)


# These built no age predicate, so the request failed.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("65 or more", (">=", 65)),
        ("65 or greater", (">=", 65)),
        ("65 or higher", (">=", 65)),
        ("50 or less", ("<=", 50)),
        ("50 or fewer", ("<=", 50)),
        ("50 or lower", ("<=", 50)),
    ],
)
def test_an_or_more_or_less_bound_keeps_the_boundary_age(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


# "=> 65" and "=< 50" built strict bounds; the others built no age predicate.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("≥ 65", (">=", 65)),
        ("=> 65", (">=", 65)),
        ("65+", (">=", 65)),
        ("65 +", (">=", 65)),
        ("65+ years", (">=", 65)),
        ("≤ 50", ("<=", 50)),
        ("=< 50", ("<=", 50)),
    ],
)
def test_an_inclusive_symbol_keeps_the_boundary_age(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


def _generate_with_age(side, details):
    age = RB.build_demographic(details, term="age", details=details)
    return SQLGenerator(use_materialized_views=True).generate_phenotype_sql(
        RB.build_requirements(**{side: [age]}), count_only=True
    )


# One number and both directions has no safe reading; the parser used to take
# whichever comparison it checked first.
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details", ["under 65 and over", "65 and over or under", "over 65 or younger", "≥ 65 or < "]
)
def test_an_age_naming_both_directions_for_one_number_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


_AGE = "EXTRACT(YEAR FROM AGE(CURRENT_DATE, p.birth_date::date))"


# ADR 0039 reads each side of a two-bound age with the single-bound parser, so
# "under 18 or 65 and over" built > 65 and dropped the 65-year-olds.
@pytest.mark.parametrize(
    "details,join,first,second",
    [
        ("under 18 or 65 and over", "OR", ("<", 18), (">=", 65)),
        ("18 and under or 65 and over", "OR", ("<=", 18), (">=", 65)),
        ("17 or less or 65+", "OR", ("<=", 17), (">=", 65)),
        ("18+ and under 65", "AND", (">=", 18), ("<", 65)),
        ("18 and over and under 65", "AND", (">=", 18), ("<", 65)),
        ("18 or more and under 65", "AND", (">=", 18), ("<", 65)),
        ("≥ 18 and =< 65", "AND", (">=", 18), ("<=", 65)),
    ],
)
def test_a_two_bound_age_reads_inclusive_phrasings_on_both_sides(details, join, first, second):
    sql, params = _generate_with_age("inclusion", details)

    assert f"({_AGE} {first[0]} :age_1 {join} {_AGE} {second[0]} :age_2)" in sql
    assert params == {"age_1": first[1], "age_2": second[1]}
    assert sql.count("p.deceased IS NOT TRUE") == 1, sql


# Reads as "<= 18" and a stray 65, or as ">= 18 and < 65"; it failed before #431 too.
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
def test_a_bare_and_under_between_two_numbers_fails_the_request(side):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, "18 and under 65")


# ADR 0043 keeps ADR 0039's rule: #431's negated rows fail instead of building <= or >=.
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "no older than 65",
        "not over 65",
        "no less than 65",
        "not younger than 65",
        "no more than 50",
    ],
)
def test_a_negated_comparative_age_still_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


@pytest.mark.parametrize(
    "details", ["65 and over", "18 and under", "65 or more", "50 or less", "65+", "≥ 65", "≤ 50"]
)
def test_an_age_parsed_since_431_brings_the_living_filter(details):
    _, _, sql = _age_predicate(details)

    assert sql.count("p.deceased IS NOT TRUE") == 1, sql


# Review of #431: a quantity word elsewhere in the details turned a strict bound
# inclusive ("> 18 (one or more encounters)" built >= 18). The quantity forms now
# count only right after the age.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("> 18 (one or more encounters)", (">", 18)),
        ("under 18 with one or fewer visits", ("<", 18)),
        ("> 65 and up to date on vaccines", (">", 65)),
        ("< 18 (pediatric, one or more visits)", ("<", 18)),
        ("65 years or more", (">=", 65)),
        ("65 years of age or more", (">=", 65)),
        ("50 years old or less", ("<=", 50)),
    ],
)
def test_a_quantity_word_counts_only_right_after_the_age(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


# A strict and an inclusive form for one bound have no single reading: "> 65 or more"
# built >= 65 and "under 65 or younger" built <= 65. "+" needs the age before it.
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "> 65 or more",
        "over 65 and up",
        "under 65 or younger",
        "over 18 or higher risk",
        "18 or older and under 65 or less",
        "18 or older and under 65 or younger",
        "+65",
    ],
)
def test_an_age_mixing_strict_and_inclusive_forms_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


# Re-review of #431: "recovered" holds "over", so the conflict checks failed a correct
# bound. A strict word counts only as a whole word.
@pytest.mark.parametrize(
    "details,expected",
    [
        (">= 18 (recovered patients)", (">=", 18)),
        (">= 18 (overweight adults)", (">=", 18)),
        ("18 or older (covered by insurance)", (">=", 18)),
        ("65 or older (moreover frail)", (">=", 65)),
        ("65 and over (recovery cohort)", (">=", 65)),
        ("<= 65 (undergoing dialysis)", ("<=", 65)),
        (">= 65 (with underlying conditions)", (">=", 65)),
        (">= 65 (founder)", (">=", 65)),
    ],
)
def test_a_strict_word_inside_another_word_is_not_a_bound(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
def test_an_age_whose_only_comparison_is_inside_a_word_fails_the_request(side):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, "65 and overweight")


# "Whole word" means bounded by letters: a digit or "_" next to the word still counts,
# as it did before #431.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("over65", (">", 65)),
        ("65over", (">", 65)),
        ("over_65", (">", 65)),
        ("more than65", (">", 65)),
        ("under18", ("<", 18)),
        ("younger than18", ("<", 18)),
    ],
)
def test_a_strict_word_against_the_number_still_counts(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
def test_a_strict_word_against_the_number_still_conflicts(side):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, "under18 or older")


# Second review of #431: "and over" before the age read inclusive, so "adults and
# over 65" built >= 65. The "and" forms count only right after the age.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("adults and over 65", (">", 65)),
        ("adults and over65", (">", 65)),
        ("seniors and over 65", (">", 65)),
        ("elderly and above 65", (">", 65)),
        ("adults and older than 65", (">", 65)),
        ("children and under 18", ("<", 18)),
        ("pediatric and below 18", ("<", 18)),
    ],
)
def test_an_and_form_before_the_age_stays_strict(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


def test_an_and_form_before_a_two_bound_age_stays_strict():
    sql, params = _generate_with_age("inclusion", "adults and over 18 and under 65")

    assert f"({_AGE} > :age_1 AND {_AGE} < :age_2)" in sql
    assert params == {"age_1": 18, "age_2": 65}


# Round 5: when "and over" misses the age (an unknown unit or punctuation between),
# its "over" built a strict > 65. An "and" form that is neither right after the age
# nor right before one fails.
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "65 yrs and over",
        "65 y/o and over",
        "65, and over",
        "65 (and over)",
        "18, and under",
        "< 65 yrs and older",
        "> 18 yrs and younger",
    ],
)
def test_an_and_form_cut_off_from_the_age_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


# #553: the extraction prompt lists "=" among the age comparisons, so an exact age builds
# age = N. "aged 65", "65 years old" and a bare "65" still fail: nothing in them says
# exact rather than a cut-off "65+" (owner's call, 2026-12-09).
@pytest.mark.parametrize(
    "details", ["= 65", "=65", "== 65", "exactly 65", "age = 65", "exactly 65 years old"]
)
def test_an_exact_age_builds_an_equality(details):
    op, value, sql = _age_predicate(details)

    assert (op, value) == ("=", 65)
    assert sql.count("p.deceased IS NOT TRUE") == 1, sql


def test_an_excluded_exact_age_removes_only_known_matches():
    sql, params = _generate_with_age("exclusion", "= 65")

    assert f"({_AGE} = :age_1) IS NOT TRUE" in sql, sql
    assert params["age_1"] == 65


@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "aged 65",
        "65",
        "65 years old",
        "!= 65",
        "!== 65",
        "=/= 65",
        "/= 65",
        "=! 65",
        "~= 65",
        "! = 65",
        "= -65",
        "= > 65",
        "age = >65",
        "age = < 50",
        "age = <18 or >65",
        "age = 65 plus",
        "= up to 65",
        "age = minimum 65",
        "reject = 65",
        "exactly 65 plus",
        "/ = 65",
        "~ = 65",
        "=\\= 65",
        "= 65 or more",
        "exactly 65 or older",
        "= > 65 exactly",
        "> or = 65",
        "exactly over 65",
    ],
)
def test_an_age_neither_exact_nor_one_bound_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


# #554: a connector other than " and " before an inclusive word read the word as strict.
@pytest.mark.parametrize(
    "details,expected",
    [
        ("65 & over", (">=", 65)),
        ("65&over", (">=", 65)),
        ("65 & up", (">=", 65)),
        ("65-and-over", (">=", 65)),
        ("65and over", (">=", 65)),
        ("65/over", (">=", 65)),
        ("65 / older", (">=", 65)),
        ("18/under", ("<=", 18)),
        ("65or older", (">=", 65)),
        ("18 & under", ("<=", 18)),
        ("18-and-under", ("<=", 18)),
    ],
)
def test_an_and_form_after_another_connector_keeps_the_boundary_age(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


@pytest.mark.parametrize(
    "details,expected",
    [
        ("equal to or greater than 65", (">=", 65)),
        ("equal to or older than 65", (">=", 65)),
        ("equal to or less than 50", ("<=", 50)),
        ("equal or greater than 65", (">=", 65)),
        ("at or above 65", (">=", 65)),
        ("at or over 65", (">=", 65)),
        ("at or older than 65", (">=", 65)),
        ("equal to or over 65", (">=", 65)),
        ("at or below 18", ("<=", 18)),
        ("equal to or under 18", ("<=", 18)),
        ("> = 65", (">=", 65)),
        ("< = 50", ("<=", 50)),
    ],
)
def test_an_equal_to_or_bound_keeps_the_boundary_age(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


# An "or" age word right before the age has no safe reading: "seniors or over 65" means
# > 65, but "on or above 65" means >= 65. Only "at or" and "equal(s) (to) or" build (#554).
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "seniors or over 65",
        "adults or older than 65",
        "children or under 18",
        "kids or younger than 18",
        "on or above 65",
        "same age or older than 65",
        "reaching or over 65",
        "on or greater than 65",
        "same or more than 65",
        "on or less than 18",
    ],
)
def test_an_or_age_word_before_the_age_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)


@pytest.mark.parametrize(
    "details,expected",
    [
        ("65 or over", (">=", 65)),
        ("65 yrs or older", (">=", 65)),
        ("18 or under", ("<=", 18)),
        ("equals or above 65", (">=", 65)),
        ("equals or greater than 65", (">=", 65)),
    ],
)
def test_an_or_age_word_after_the_age_stays_inclusive(details, expected):
    op, value, _ = _age_predicate(details)

    assert (op, value) == expected


# The "or" inside "at or above 65" isn't the join between two bounds. It was read as one,
# so "under 18 or at or above 65" failed and "under 18, at or above 65" built > 65 (#571).
@pytest.mark.parametrize(
    "details,join,first,second",
    [
        ("under 18 or at or above 65", "OR", ("<", 18), (">=", 65)),
        ("18 or younger or at or above 65", "OR", ("<=", 18), (">=", 65)),
        ("at or below 17 or over 65", "OR", ("<=", 17), (">", 65)),
        ("at or above 18 and under 65", "AND", (">=", 18), ("<", 65)),
        ("equal to or greater than 18 and at or below 65", "AND", (">=", 18), ("<=", 65)),
        ("over 18 and equal to or under 65", "AND", (">", 18), ("<=", 65)),
        ("at or-below 18 or at or over 65", "OR", ("<=", 18), (">=", 65)),
        ("under 18 or at-or-above 65", "OR", ("<", 18), (">=", 65)),
        ("under 18 or at/or above 65", "OR", ("<", 18), (">=", 65)),
        ("under 18 or at or/above 65", "OR", ("<", 18), (">=", 65)),
    ],
)
def test_an_at_or_bound_in_a_two_bound_age_keeps_the_boundary_age(details, join, first, second):
    sql, params = _generate_with_age("inclusion", details)

    assert f"({_AGE} {first[0]} :age_1 {join} {_AGE} {second[0]} :age_2)" in sql
    assert params == {"age_1": first[1], "age_2": second[1]}


# With the "or" in "at or" set aside, a comma is the only join left, and a comma isn't a
# join ("under 18, over 65" fails too), so these fail instead of building > 65. An "at or"
# that no age word follows, and an "or equal" after the join, fail too (#571).
@pytest.mark.parametrize("side", ["inclusion", "exclusion"])
@pytest.mark.parametrize(
    "details",
    [
        "under 18, at or above 65",
        "18 or younger, at or above 65",
        "< 18; at or above 65",
        "at or below 18, over 65",
        "under 18 or at or > 65",
        "over 18 and at or < 65",
        "under 18 or at or just above 65",
        "over 18 and at or just under 65",
        "under 18 or equal, at or above 65",
        "under 18 or equal or over 65",
        "at or > 65",
        "at or just above 65",
        "under 18, at or-above 65",
        "under 18, at-or-above 65",
        "65 at or above, at or-below 18",
        "under 18 or-equal, at or above 65",
        "under 18 or (equal), at or above 65",
        "over 65 or/equal, at or under 18",
    ],
)
def test_an_at_or_bound_with_no_join_word_fails_the_request(side, details):
    with pytest.raises(ValueError, match="A demographic concept produced no SQL condition"):
        _generate_with_age(side, details)
