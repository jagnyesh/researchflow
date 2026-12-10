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
| `seniors or over 65` | `>= 65` | `> 65`; no word list separates it from `on or above 65` (`>= 65`) |
| `children or under 18` | `<= 18` | `< 18` |
| `= 65`, `exactly 65` | fails | `= 65` |
| `= 65 or more`, `exactly 65 or older` | `>= 65` | no single reading |

**Decision.**

- **`=` and `exactly` build an exact age.** `= 65`, `=65`, `== 65` and `exactly 65` build `EXTRACT(YEAR FROM AGE(...)) = :n`. The owner chose this scope on 2026-12-09. The prompt keeps listing `=`, so no eval re-baseline is needed ([ADR 0041](0041-extraction-eval-gate-replays-recorded-wire-responses.md)).
- **`aged N`, `N years old` and a bare `N` still fail.** Nothing in them says exact rather than a cut-off `N+`.
- **An exact age allows only filler words around it**: `age`, `is`, `of`, `old`, `year`, `years`, `yrs` and `exactly`. Any other word may be a bound or a negation the parser doesn't know, so `age = 65 plus`, `= up to 65`, `age = minimum 65` and `reject = 65` fail instead of building `= 65`. `= 65 (at enrollment)` fails too.
- **An exact mark (`=` or `exactly`) that doesn't make an exact age fails the request**, the way a strict-plus-inclusive bound fails under ADR 0043. `= 65 or more`, `exactly 65 or older`, `exactly over 65` and `> or = 65` fail, and so do the not-equal notations `!= 65`, `! = 65`, `=/= 65`, `/= 65` and `~= 65`.
- **`&`, `-and-`, and a `/` between the number and an age word read as `and`, and a number run into `and` or `or` gets its space back.** `65 & over`, `65&over`, `65 & up`, `65-and-over`, `65/over`, `65and over` and `65or older` build `>= 65`. `18 & under` and `18/under` build `<= 18`. `65/over` reads the same whether the slash meant `and` or `or`.
- **`> = N`, `equal to or greater than N`, `equal or greater than N`, `at or above N` and `at or over N` build `>= N`.** `< = N`, `equal to or less than N`, `at or below N` and `at or under N` build `<= N`. The `at or` and `equal to or` forms are matched whole, so the rule below never makes them strict. A spaced `= > N` or `= < N` fails: the `=` may be a label before a strict bound (`age = >65`), and reading it as `=>` would add the boundary age.
- **`65over` and `over65` keep building `> 65`**, as ADR 0043 pins.
- **An `or` age word right before the number fails**, unless it is `at or` or `equal(s) (to) or`, which build inclusive bounds. `seniors or over 65` means `> 65`, but `on or above 65` and `reaching or over 65` mean `>= 65`, and no word list can tell them apart, so `seniors or over 65`, `on or greater than 65` and `children or under 18` fail. The owner chose this on 2026-12-10 over building `> 65` with a list of inclusive exceptions. Right after the number, an `or` age word stays inclusive: `65 or over` and `65 yrs or older` build `>= 65`.

**Considered options.**

- *Drop `=` from the extraction prompt.* Exact ages would keep failing. The prompt change would need an eval re-baseline, and researchers do ask for one exact age.
- *Also build `aged N` and a bare `N`.* A cut-off `65+` or `aged 65 and over` would then silently become an exact age.
- *Fail every connector form in #554.* `65 & over` has one reading, so failing it loses a cohort the researcher stated plainly.
- *Fail a strict word after the number with any punctuation between, as in `65 (over)`.* This would also fail correct bounds with a note after them, such as `> 65 (over the past year)`. It's left as ADR 0043 had it.

**Consequences.**

- An exact age is an age criterion, so [ADR 0035](0035-formal-age-cohorts-living-only.md)'s living-only filter applies. An excluded exact age wraps as `(... = :n) IS NOT TRUE`, so a patient with an unknown birth date stays ([ADR 0036](0036-formal-criteria-build-or-fail.md)).
- An exact age can't be one side of a two-bound age: `= 65 or < 18` fails, as any pair that isn't one lower and one upper bound does.
- An `=` left over that is neither an exact age nor part of an inclusive symbol fails the request. `> or = 65`, `! = 65`, `/ = 65`, `= -65` and `age = >65` used to build a bound or fail, and now all fail.
- An `=` used as a label now fails a bound that used to build: `age = 65+`, `age = 65 or older`, `age = over 65`, `age = >= 65`, `age = >65`, `> 65, sex = female`. This costs requests but never builds a wrong cohort. `<18 &/or >65` fails too, because `&` becomes a second join.
- None of the `details` values in `tests/eval/fixtures/*.json` parses differently (61 distinct values by one extractor, 63 by another; **measured**), so the eval gate reads them as before.
