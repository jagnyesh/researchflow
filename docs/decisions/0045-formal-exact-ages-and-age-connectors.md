---
sprint: null
date: 2026-12-09
status: accepted
supersedes: []
superseded_by: null
related: [0043-formal-inclusive-age-phrasings.md, 0036-formal-criteria-build-or-fail.md, 0035-formal-age-cohorts-living-only.md]
---

# Exact ages build an equality, and connector-joined age words keep their bound (#553, #554)

**Problem.** Two gaps were left after [ADR 0043](0043-formal-inclusive-age-phrasings.md) in `SQLGenerator._parse_age_bound` and `_parse_age_details` (`app/utils/sql_generator.py`). The extraction prompt lists `=` among the age comparisons, but no exact age built, so `= 65` and `exactly 65` failed the request (#553). Some phrasings also built the wrong boundary without an error (#554). A direct call to `_parse_age_details` on `380b0fb` gave these results (**measured**):

| Details | Built | Meant |
|---|---|---|
| `65 & over`, `65-and-over`, `65/over`, `65and over` | `> 65` | `>= 65` |
| `equal to or greater than 65`, `> = 65` | `> 65` | `>= 65` |
| `equal to or less than 50`, `< = 50` | `< 50` | `<= 50` |
| `seniors or over 65` | `>= 65` | `> 65` |
| `children or under 18` | `<= 18` | `< 18` |
| `= 65`, `exactly 65` | fails | `= 65` |
| `= 65 or more`, `exactly 65 or older` | `>= 65` | no single reading |

**Decision.**

- **`=` and `exactly` build an exact age.** `= 65`, `=65`, `== 65` and `exactly 65` build `EXTRACT(YEAR FROM AGE(...)) = :n`. The owner chose this scope on 2026-12-09. The prompt keeps listing `=`, so no eval re-baseline is needed ([ADR 0041](0041-extraction-eval-gate-replays-recorded-wire-responses.md)).
- **`aged N`, `N years old` and a bare `N` still fail.** Nothing in them says exact rather than a cut-off `N+`.
- **An exact age that also names a bound fails**, the way a strict-plus-inclusive bound fails under ADR 0043. `= 65 or more`, `exactly 65 or older`, `exactly over 65` and `> or = 65` fail. `!= 65` fails as it did before.
- **`&`, `-and-`, and a `/` between the number and an age word read as `and`, and a number run into `and` or `or` gets its space back.** `65 & over`, `65&over`, `65 & up`, `65-and-over`, `65/over`, `65and over` and `65or older` build `>= 65`. `18 & under` and `18/under` build `<= 18`. `65/over` reads the same whether the slash meant `and` or `or`.
- **`> = N` and `equal to or greater than N` build `>= N`.** `< = N` and `equal to or less than N` build `<= N`. A spaced `= > N` or `= < N` fails: the `=` may be a label before a strict bound (`age = >65`), and reading it as `=>` would add the boundary age.
- **`65over` and `over65` keep building `> 65`**, as ADR 0043 pins.
- **An `or` age word right before the number is strict.** ADR 0043 made this rule for the `and` forms, and it now covers the `or` forms too. `seniors or over 65` builds `> 65` and `children or under 18` builds `< 18`. Right after the number, an `or` age word stays inclusive anywhere in the details: `65 or over` and `65 yrs or older` build `>= 65`.

**Considered options.**

- *Drop `=` from the extraction prompt.* Exact ages would keep failing. The prompt change would need an eval re-baseline, and researchers do ask for one exact age.
- *Also build `aged N` and a bare `N`.* A cut-off `65+` or `aged 65 and over` would then silently become an exact age.
- *Fail every connector form in #554.* `65 & over` has one reading, so failing it loses a cohort the researcher stated plainly.
- *Fail a strict word after the number with any punctuation between, as in `65 (over)`.* This would also fail correct bounds with a note after them, such as `> 65 (over the past year)`. It's left as ADR 0043 had it.

**Consequences.**

- An exact age is an age criterion, so [ADR 0035](0035-formal-age-cohorts-living-only.md)'s living-only filter applies. An excluded exact age wraps as `(... = :n) IS NOT TRUE`, so a patient with an unknown birth date stays ([ADR 0036](0036-formal-criteria-build-or-fail.md)).
- An exact age can't be one side of a two-bound age: `= 65 or < 18` fails, as any pair that isn't one lower and one upper bound does.
- An `=` left over that is neither an exact age nor part of an inclusive symbol fails the request. `> or = 65`, `! = 65`, `/ = 65`, `= -65` and `age = >65` used to build a bound or fail, and now all fail.
- None of the 61 distinct `details` values in `tests/eval/fixtures/*.json` parses differently (**measured**), so the eval gate reads them as before.
