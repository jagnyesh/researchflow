"""
SQL Generator for Phenotype Definitions

Converts structured requirements to SQL-on-FHIR queries.

Security: Uses parameterized queries to prevent SQL injection
"""

from typing import Dict, Any, List, Tuple
import logging
import re

logger = logging.getLogger(__name__)


class SQLGenerator:
    """
    Generate SQL queries from structured phenotype requirements

    Security: All methods return parameterized SQL with bound parameters
    to prevent SQL injection vulnerabilities.
    """

    _CONCEPT_TYPES = ("condition", "demographic", "demographics", "lab", "medication", "procedure")
    # A negated gender or age fails rather than build the inverse (ADR 0039). "excluded"
    # is absent: inside an exclusion criterion it restates the list (ADR 0036).
    _NEGATION = re.compile(
        r"\b(?:not|no|non|but|never|nobody|none|cannot|minus|besides|without|ineligible"
        r"|except\w*|exclu(?!ded\b|sively\b)\w*|excl|omit\w*|disqualif\w*|remov\w*"
        r"|other\s+than|aside\s+from|rather\s+than|instead\s+of)\b|\bw/o\b|n['’]t\b"
    )
    # Inclusive forms that follow the number ("65 or older", "65 and over"). The single-bound
    # parser and the two-bound suffix read the same list so they can't drift (ADR 0043).
    # Quantity words and the "and" forms count only right after the age: in "> 18 (one or
    # more encounters)" the "or more" isn't about the age, and "adults and over 65" is > 65.
    # The "or" age words count anywhere except right before a number, where "seniors or
    # over 65" fails (#554).
    _AGE_RIGHT_AFTER = r"(?<=\d)(?:\s*years?(?:\s+of\s+age|\s+old)?)?\s*"
    _AGE_GE_AFTER = (
        rf"{_AGE_RIGHT_AFTER}(?:\+|\bor\s+(?:more|greater|higher)\b"
        r"|\band\s+(?:up\b(?!\s+to\b)|(?:older|over|above)\b))"
        r"|\bor\s+(?:older|over|above)\b(?!\s*(?:than\s*)?\d)"
    )
    _AGE_LE_AFTER = (
        rf"{_AGE_RIGHT_AFTER}(?:\bor\s+(?:less|fewer|lower)\b|\band\s+(?:younger|under|below)\b)"
        r"|\bor\s+(?:younger|under|below)\b(?!\s*(?:than\s*)?\d)"
    )
    # The "or" in "at or above 65" and "equal to or under 18" names an inclusive bound
    # (#554). It is never the join between two bounds (#571).
    # "at-or-above", "at/or above" and "at or-below" are spelled the same way.
    _AT_OR = r"\b(?:at|equals?(?:\s+to)?)[\s/-]+or[\s/-]+"
    # "familial" and "FH" are left out: they also name the patient's own diagnosis,
    # as in familial hypercholesterolemia.
    _FAMILY_HISTORY = re.compile(
        r"\bfamily[\s_-]+(?:medical[\s_-]+)?(?:history|hx)\b"
        r"|\b(?:maternal|paternal)[\s_-]+history\b|\bfirst[\s-]+degree[\s-]+relative",
        re.I,
    )

    def __init__(self, use_materialized_views: bool = True):
        """
        Initialize SQL generator with schema configuration

        Args:
            use_materialized_views: If True, generates SQL for sqlonfhir materialized views.
                                   If False, generates SQL for legacy HAPI FHIR schema.
        """
        self._param_counter = 0
        self._has_age_filter = False
        self.use_materialized_views = use_materialized_views

        # Configure schema and table names based on mode
        if use_materialized_views:
            # Materialized views schema (production)
            self.schema = "sqlonfhir"
            self.patient_table = "patient_demographics"
            self.condition_table = "condition_simple"
            self.observation_table = "observation_labs"
            # Column mappings for materialized views
            self.patient_id_column = "patient_id"  # Not "id"
            # condition_simple stores the same diagnosis under three columns
            # depending on the source coding system. Match against all three:
            # ICD-10-coded data populates icd10_display, SNOMED-coded data
            # (Synthea) populates snomed_display, code_text is the canonical
            # free-text from FHIR code.text and is populated regardless. A
            # prior change to a single column (icd10_display) silently zeroed
            # the cohort on SNOMED-source datasets.
            self.condition_code_columns = ("code_text", "icd10_display", "snomed_display")
            self.observation_code_column = "code"
            # Lab criteria match by name: code_text is FHIR code.text, code_display the
            # coding display; either may be the populated one.
            self.observation_text_columns = ("code_text", "code_display")
            # The gold set's signed-off insulin oracle matches these two (ADR 0036).
            self.medication_table = "medication_requests"
            self.medication_text_columns = ("medication_display", "medication_text")
            self.procedure_table = "procedure_history"
            self.procedure_text_columns = ("code_text", "snomed_display", "cpt_display")
        else:
            # Legacy HAPI FHIR schema (deprecated)
            self.schema = None
            self.patient_table = "patient"
            self.condition_table = "condition"
            self.observation_table = "observation"
            # Column mappings for legacy schema
            self.patient_id_column = "id"
            self.condition_code_columns = ("code_display",)
            self.observation_code_column = "code_display"
            self.observation_text_columns = ("code_display",)
            self.medication_table = "medication_request"
            self.medication_text_columns = ("code_display",)
            self.procedure_table = "procedure"
            self.procedure_text_columns = ("code_display",)

        # Back-compat alias for callers that still read condition_code_column.
        # Keep the most semantically informative single column for any code
        # path that still expects a single string.
        self.condition_code_column = self.condition_code_columns[0]

    def _get_param_name(self, prefix: str = "p") -> str:
        """Generate unique parameter name"""
        self._param_counter += 1
        return f"{prefix}_{self._param_counter}"

    def _reset_param_counter(self):
        """Reset parameter counter for new query"""
        self._param_counter = 0
        self._has_age_filter = False

    def _build_table_name(self, table: str) -> str:
        """
        Build fully-qualified table name with schema prefix if configured

        Args:
            table: Base table name (patient_table, condition_table, etc.)

        Returns:
            Fully-qualified table name (e.g., "sqlonfhir.patient_demographics" or "patient")
        """
        if self.schema:
            return f"{self.schema}.{table}"
        return table

    def _build_select_fields(self, data_elements: List[str]) -> List[str]:
        """
        Build SELECT field list from requested data elements

        Maps user-requested data elements to actual database columns.
        Gracefully handles unavailable fields by logging warnings.

        Args:
            data_elements: List of requested data element names (e.g., ["demographics", "address"])

        Returns:
            List of column names to include in SELECT clause
        """
        # Hardcoded mapping of data elements to actual database columns
        # Based on sqlonfhir.patient_demographics ViewDefinition columns:
        # id, patient_id, active, birth_date, gender, deceased, deceased_date,
        # family_name, given_name, full_name, phone, email, address_line, city,
        # state, postal_code, country
        field_mapping = {
            "demographics": ["family_name", "given_name", "birth_date", "gender"],
            "family name": ["family_name"],
            "given name": ["given_name"],
            "date of birth": ["birth_date"],
            "birth_date": ["birth_date"],
            "birthdate": ["birth_date"],
            "dob": ["birth_date"],
            "gender": ["gender"],
            "address": ["address_line", "city", "state", "postal_code", "country"],
            "phone": ["phone"],
            "email": ["email"],
        }

        # Always include patient_id
        patient_id_col = self.patient_id_column
        fields = [f"p.{patient_id_col} as patient_id"]

        if not data_elements:
            # Default to basic demographics if no elements specified
            logger.info("No data_elements specified, defaulting to basic demographics")
            fields.extend(["p.family_name", "p.given_name", "p.birth_date", "p.gender"])
            return fields

        # Track which elements we successfully map
        mapped_elements = set()
        unavailable_elements = []

        for element in data_elements:
            element_lower = element.lower().strip()

            if element_lower in field_mapping:
                columns = field_mapping[element_lower]
                if not columns:
                    # Empty list means field not available in schema yet
                    unavailable_elements.append(element)
                    logger.warning(
                        f"✗ Data element '{element}' not yet available in materialized views, skipping"
                    )
                else:
                    for col in columns:
                        field_str = f"p.{col}"
                        if field_str not in fields:
                            fields.append(field_str)
                    mapped_elements.add(element)
                    logger.debug(f"✓ Mapped data element '{element}' → {columns}")
            else:
                unavailable_elements.append(element)
                logger.warning(f"✗ Data element '{element}' not available in schema, skipping")

        # Log summary
        if unavailable_elements:
            logger.info(
                f"Skipped {len(unavailable_elements)} unavailable data elements: {unavailable_elements}"
            )
        if mapped_elements:
            logger.info(
                f"Successfully mapped {len(mapped_elements)} data elements: {list(mapped_elements)}"
            )

        return fields

    def generate_phenotype_sql(
        self, requirements: Dict[str, Any], count_only: bool = False
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Generate SQL-on-FHIR query from requirements

        Args:
            requirements: Structured requirements dict
            count_only: If True, generate COUNT query for estimation

        Returns:
            Tuple of (SQL query string, parameters dict)

        Security:
            Uses parameterized queries to prevent SQL injection
        """
        # Reset parameter counter for new query
        self._reset_param_counter()
        params = {}

        inclusion = requirements.get("inclusion_criteria", [])
        exclusion = requirements.get("exclusion_criteria", [])
        time_period = requirements.get("time_period", {})
        data_elements = requirements.get("data_elements", [])

        # Build base patient query
        patient_id_col = self.patient_id_column
        if count_only:
            select_clause = f"SELECT COUNT(DISTINCT p.{patient_id_col}) as patient_count"
        else:
            # Use dynamic field selection based on requested data elements
            fields = self._build_select_fields(data_elements)
            select_clause = "SELECT DISTINCT\n    " + ",\n    ".join(fields)

        from_clause = f"FROM {self._build_table_name(self.patient_table)} p"
        where_clauses = []

        # Add inclusion criteria
        if inclusion:
            inclusion_conditions, inclusion_params = self._build_criteria_conditions(
                inclusion, include=True
            )
            if inclusion_conditions:
                where_clauses.extend(inclusion_conditions)
                params.update(inclusion_params)

        # Add exclusion criteria
        if exclusion:
            exclusion_conditions, exclusion_params = self._build_criteria_conditions(
                exclusion, include=False
            )
            if exclusion_conditions:
                where_clauses.extend(exclusion_conditions)
                params.update(exclusion_params)

        # Add time period filter if specified
        if time_period.get("start") or time_period.get("end"):
            time_conditions, time_params = self._build_time_conditions(time_period)
            if time_conditions:
                where_clauses.extend(time_conditions)
                params.update(time_params)

        if self._has_age_filter:
            # Age is computed from today, which is meaningless for the dead, so an
            # age cohort is living-only; IS NOT TRUE keeps a NULL flag (#403, ADR 0035).
            where_clauses.insert(0, "p.deceased IS NOT TRUE")

        # Construct final query
        where_clause = ""
        if where_clauses:
            where_clause = "WHERE " + " AND ".join(where_clauses)

        sql = f"{select_clause}\n{from_clause}\n{where_clause}"

        logger.debug(f"Generated SQL with {len(where_clauses)} WHERE clauses")
        logger.debug(f"Parameters: {sorted(params)}")
        return sql, params

    def _normalize_criterion(self, criterion: Dict) -> Dict:
        """
        Normalize criterion to ensure it has 'concepts' structure.

        Handles both formats:
        1. Nested (expected): {"description": "...", "concepts": [{...}]}
        2. Flat (legacy): {"type": "...", "code": "...", "description": "..."}

        Args:
            criterion: Raw criterion dict

        Returns:
            Normalized criterion with "concepts" key
        """
        # If already has concepts, return as-is
        if "concepts" in criterion and criterion["concepts"]:
            return criterion

        # Convert flat structure to nested format
        logger.debug("Converting a flat criterion to nested format")

        # Check if this is a flat criterion
        if "type" in criterion:
            # Flat structure: {"type": "condition", "code": "diabetes", ...}
            concept = {
                "type": criterion.get("type"),
                "term": criterion.get("code") or criterion.get("value") or criterion.get("term"),
                "details": criterion.get("description", ""),
            }

            normalized = {"description": criterion.get("description", ""), "concepts": [concept]}

            return normalized

        # If no recognizable structure, return as-is (will result in empty concepts)
        logger.warning("Criterion has unrecognized structure")
        return criterion

    def _concept_label(self, concept_type: Any) -> str:
        # Errors name only a known type: term and details are PHI-adjacent.
        if concept_type in self._CONCEPT_TYPES:
            return f"A {concept_type} concept"
        return "An unsupported concept type"

    def _build_criteria_conditions(
        self, criteria: List[Dict], include: bool = True
    ) -> Tuple[List[str], Dict[str, Any]]:
        """
        Build SQL conditions from criteria

        Args:
            criteria: List of criterion dicts
            include: True for inclusion, False for exclusion

        Returns:
            Tuple of (List of SQL condition strings, parameters dict)
        """
        conditions = []
        params = {}

        logger.info(
            f"[SQLGenerator] Building criteria conditions for {len(criteria)} criteria (include={include})"
        )

        for i, criterion in enumerate(criteria):
            # Normalize criterion to ensure it has "concepts" structure
            criterion = self._normalize_criterion(criterion)

            concepts = criterion.get("concepts", [])

            logger.debug(f"Processing a criterion with {len(concepts)} concepts")
            if not concepts:
                # Unfiltered SQL would count everyone as the cohort (#264).
                raise ValueError("A criterion has no concepts, so it generated 0 WHERE conditions")

            for concept in concepts:
                concept_type = concept.get("type")
                term = concept.get("term")
                built = len(conditions)
                details = concept.get("details")
                details_text = "" if details is None else str(details)
                if include and re.search(r"\bexcluded\b", details_text, re.I):
                    # Building it would select the patients the researcher meant to
                    # exclude; the marker is free text, so fail rather than negate.
                    raise ValueError(
                        f"{self._concept_label(concept_type)} in an inclusion criterion is "
                        "marked excluded; submit it as an exclusion criterion"
                    )
                if concept_type == "medication" and re.search(
                    r"\bdrug[\s-]+class(?:es)?\b", details_text, re.I
                ):
                    # A class name matches no prescription, so an inclusion would
                    # count 0 and an exclusion remove no one (#455 expands classes).
                    raise ValueError(
                        "A medication concept names a drug class, which can't be "
                        "matched by name yet"
                    )
                term_text = term if isinstance(term, str) else ""
                if concept_type == "condition" and self._FAMILY_HISTORY.search(
                    f"{term_text} {details_text}"
                ):
                    # The meant record is a relative's (FamilyMemberHistory), which
                    # no view reads; the patient's own condition is wrong in either list.
                    raise ValueError(
                        "A condition concept names a family history, which can't be matched yet"
                    )

                if concept_type in ("condition", "lab", "medication", "procedure") and not (
                    isinstance(term, str) and term.strip()
                ):
                    # LIKE '%%' matches every record and '%None%' or a list's repr
                    # matches none; the guard below fails the request.
                    pass
                elif concept_type == "condition":
                    # Build condition query
                    condition, condition_params = self._build_condition_clause(term, include)
                    if condition:
                        logger.debug("Added condition clause")
                        conditions.append(condition)
                        params.update(condition_params)

                elif concept_type in ("demographic", "demographics"):
                    # Accept both singular ("demographic" — what the LLM
                    # extractor and RequirementsBuilder produce) and plural.
                    condition, demo_params = self._build_demographic_clause(
                        term, concept.get("details", "")
                    )
                    if condition and not include:
                        # IS NOT TRUE, not NOT: a NULL gender or birth date is not
                        # known to match the exclusion, so the patient stays (#310).
                        condition = f"({condition}) IS NOT TRUE"
                    if condition:
                        logger.info(f"✓ Added demographic filter with params {sorted(demo_params)}")
                        conditions.append(condition)
                        params.update(demo_params)
                    else:
                        logger.warning("✗ No demographic clause generated")

                elif concept_type == "lab":
                    # Build lab value query
                    condition, lab_params = self._build_lab_clause(term, include)
                    if condition:
                        logger.debug("Added lab clause")
                        conditions.append(condition)
                        params.update(lab_params)

                elif concept_type in ("medication", "procedure"):
                    table, columns = {
                        "medication": (self.medication_table, self.medication_text_columns),
                        "procedure": (self.procedure_table, self.procedure_text_columns),
                    }[concept_type]
                    condition, record_params = self._build_exists_clause(
                        table, columns, term, include
                    )
                    conditions.append(condition)
                    params.update(record_params)

                if len(conditions) == built:
                    # A dropped concept silently widens the cohort (ADR 0036). Name
                    # only a known type: term and details are PHI-adjacent.
                    raise ValueError(
                        f"{self._concept_label(concept_type)} produced no SQL condition"
                    )

        logger.info(
            f"[SQLGenerator] Generated {len(conditions)} WHERE conditions from {len(criteria)} criteria"
        )
        logger.info(f"[SQLGenerator] Parameters: {sorted(params)}")
        return conditions, params

    def _build_condition_clause(
        self, condition_term: str, include: bool
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Build SQL for condition/diagnosis criterion

        IMPORTANT: Uses LOWER() for case-insensitive matching to avoid missing patients
        due to capitalization variations (e.g., "Diabetes" vs "diabetes").

        Example: Without LOWER(), the query "diabetes" would miss patients with
        "Diabetes mellitus type 2" (capital D), leading to incorrect cohort counts.

        Returns:
            Tuple of (SQL condition string, parameters dict)
        """
        operator = "EXISTS" if include else "NOT EXISTS"
        param_name = self._get_param_name("condition")
        params = {param_name: f"%{condition_term}%"}

        condition_table = self._build_table_name(self.condition_table)
        patient_id_col = self.patient_id_column

        # OR across every diagnosis-text column the MV exposes so SNOMED-
        # only, ICD-10-only, and mixed deployments all match. Mirrors the
        # text-matching pattern in app/agents/phenotype_agent.py.
        col_match = " OR ".join(
            f"LOWER(c.{col}) LIKE LOWER(:{param_name})" for col in self.condition_code_columns
        )

        # nosec B608 - Table/column names from validated configuration, parameters are bound
        # CRITICAL: LOWER() is required for case-insensitive matching (see docstring)
        sql = f"""{operator} (
        SELECT 1 FROM {condition_table} c
        WHERE c.patient_id = p.{patient_id_col}
        AND ({col_match})
    )"""

        return sql, params

    @staticmethod
    def _parse_age_details(details: str) -> Tuple[Any, Any]:
        """
        Parse an age comparison from free-form details.

        Issue #51 (Sprint 6.5c, 2026-05-18): the LLM's medical-concept prompt
        documents `details: 'between 18 and 40'` as a canonical age-range
        format. The pre-fix parser only handled comparison ops (>/<) and
        silently dropped any range-shaped input. Sprint 6.5c stress test
        showed 28% (7/25) of demographic inputs hit this path. Now returns
        ('BETWEEN', (lo, hi)) for range syntax so _build_demographic_clause
        can emit a BETWEEN SQL predicate.

        Return shapes:
          - (">", int_age) / ("<", int_age) for strict comparisons
          - (">=", int_age) / ("<=", int_age) for inclusive ones ("65 or older")
          - ("=", int_age) for an exact age ("= 65", "exactly 65"; #553)
          - ("BETWEEN", (lo, hi)) for inclusive ranges
          - ("AND", ((op, lo), (op, hi))) for a lower and an upper bound (#456)
          - ("OR", ((op, lo), (op, hi))) for below one age or above a higher one
          - (None, None) when no parseable age constraint is present
        """
        if not details:
            return None, None
        text = details.lower().strip()
        # "65 & over", "65-and-over", "65/over" and "65and over" are "65 and over" (#554).
        slash = r"(?<=\d)\s*/\s*(?=(?:older|over|above|up|younger|under|below)\b)"
        text = re.sub(rf"\s*&\s*|-and-|{slash}", " and ", text)
        text = re.sub(r"(?<=\d)(?=(?:and|or)\b)", " ", text)
        if SQLGenerator._NEGATION.search(text):
            # "not over 65" used to build > 65.
            return None, None

        # Try range syntax first ("between X and Y"). Matches the LLM's
        # canonical age-range format per _MEDICAL_CONCEPTS_SYSTEM_PROMPT.
        # Trailing comments (e.g., "between 20 and 29 (in their 20s)") are
        # ignored by the partial-match regex.
        range_match = re.search(r"between\s+(\d+)\s+and\s+(\d+)", text)
        if range_match:
            lo, hi = int(range_match.group(1)), int(range_match.group(2))
            return "BETWEEN", (lo, hi)

        numbers = list(re.finditer(r"\d+", text))
        if len(numbers) == 1:
            return SQLGenerator._parse_age_bound(text)
        if len(numbers) != 2:
            # The parser used to take the first number and drop the rest (#456).
            return None, None
        first, second = numbers
        # "18 or older and under 65": the "or older" belongs to a first bound that has
        # no comparison of its own. In "under 18 or over 65" it starts the second.
        suffix = None
        if SQLGenerator._parse_age_bound(text[: first.end()])[0] is None:
            # match() at pos, not on a slice, so "(?<=\d)" in "18+" sees the digit.
            suffix = re.compile(
                rf"\s*(?:{SQLGenerator._AGE_GE_AFTER}|{SQLGenerator._AGE_LE_AFTER})"
            ).match(text, first.end(), second.start())
        start = suffix.end() if suffix else first.end()
        # Blank out the "or" in "at or above 65" so it can't be taken as the join (#571).
        between = re.sub(
            SQLGenerator._AT_OR, lambda m: " " * len(m.group()), text[start : second.start()]
        )
        joins = list(re.finditer(r"\b(and|or)\b", between))
        if len(joins) != 1:
            return None, None
        join = joins[0]
        if join.group(1) == "or" and re.match(r"[^a-z0-9]*equal", text[start + join.end() :]):
            # "under 18 or equal, at or above 65": the "or" belongs to "or equal" (#571).
            return None, None
        bounds = (
            SQLGenerator._parse_age_bound(text[: start + join.start()]),
            SQLGenerator._parse_age_bound(text[start + join.end() :]),
        )
        lower = [b for b in bounds if b[0] in (">", ">=")]
        upper = [b for b in bounds if b[0] in ("<", "<=")]
        if len(lower) != 1 or len(upper) != 1:
            return None, None
        (lower,), (upper,) = lower, upper
        # The shape check, in whole years: AND must admit at least one age and OR must
        # leave at least one out, so "> 18 and < 19" and "<= 17 or >= 18" fail.
        youngest = lower[1] + (lower[0] == ">")
        oldest = upper[1] - (upper[0] == "<")
        if join.group(1) == "and" and youngest <= oldest:
            return "AND", (lower, upper)
        if join.group(1) == "or" and oldest + 1 < youngest:
            return "OR", (upper, lower)
        return None, None

    @staticmethod
    def _parse_age_bound(text: str) -> Tuple[Any, Any]:
        """Read one comparison and its age from text holding exactly one number."""
        # Inclusive forms first: "65 or over" contains "over" and ">=" contains ">" (#404).
        # Word boundaries keep "senior over 65" strict.
        # "> = 65", "equal to or greater than 65" and "at or above 65" too (#554).
        at_or = SQLGenerator._AT_OR
        ge_pattern = (
            rf">\s*=|=>|≥|\bat least\b|{at_or}(?:greater|more|higher|older|over|above)"
            rf"(?:\s+than)?\b|{SQLGenerator._AGE_GE_AFTER}"
        )
        le_pattern = (
            rf"<\s*=|=<|≤|\bat most\b|{at_or}(?:less|fewer|lower|younger|under|below)"
            rf"(?:\s+than)?\b|{SQLGenerator._AGE_LE_AFTER}"
        )
        # Whole words: "recovered" holds "over" and "undergoing" holds "under". Letters bound
        # them, not \b, so "over65" still counts.
        gt_words = r"(?<![a-z])(?:greater than|more than|older than|above|over)(?![a-z])"
        lt_words = r"(?<![a-z])(?:less than|fewer than|younger than|below|under)(?![a-z])"
        ge = re.search(ge_pattern, text)
        le = re.search(le_pattern, text)
        # Strict forms are read from what the inclusive ones leave, so the "over" in
        # "65 or over" isn't a second, strict bound.
        rest = re.sub(f"{ge_pattern}|{le_pattern}", " ", text)
        gt = ">" in rest or re.search(gt_words, rest)
        lt = "<" in rest or re.search(lt_words, rest)
        # Exact only when "=" or "==" is the only symbol left, or "exactly" with none, and
        # every word left is filler: "!=", "! = 65", "age = 65 plus" and "reject = 65" fail.
        sym = re.sub(r"[\sa-z0-9().:,']", "", rest)
        filler = {"age", "is", "of", "old", "year", "years", "yrs", "exactly"}
        eq = set(re.findall(r"[a-z]+", rest)) <= filler and (
            sym in ("=", "==") or (sym == "" and re.search(r"\bexactly\b", rest))
        )
        # An "and over" left in rest missed the age before it; unless an age follows
        # ("adults and over 65"), it meant inclusive and must not build > 65.
        and_form = r"\band\s+(?:older|over|above|younger|under|below)\b(?!\s*(?:than\s*)?\d)"
        # An "or" age word right before the age ("seniors or over 65") has no safe reading:
        # "on or above 65" is inclusive, "seniors or over 65" strict. "at or" and "equal to
        # or" were read as inclusive above; every other one fails (#554).
        or_form = (
            r"\bor\s+(?:older|over|above|younger|under|below|greater|more|higher|less|fewer|lower)"
            r"\b(?=\s*(?:than\s*)?\d)"
        )
        # An "at or" with no age word right after it ("at or > 65", "at or just above 65")
        # isn't read above; the strict form left over would drop the boundary age (#571).
        if re.search(and_form, rest) or re.search(or_form, rest) or re.search(at_or, rest):
            return None, None
        if (ge or gt) and (le or lt):
            # "under 65 and over": one number, both directions (ADR 0043).
            return None, None
        exact_mark = "=" in sym or re.search(r"\bexactly\b", rest)
        if (eq and (ge or gt or le or lt)) or (exact_mark and not eq):
            # "= 65 or more" is exact and a bound for one number; "> or = 65", "! = 65" and
            # "exactly over 65" hold an exact mark that is neither (#553).
            return None, None
        if (ge and gt) or (le and lt):
            # "> 65 or more": strict and inclusive for one bound (ADR 0043).
            return None, None
        op = None
        if eq:
            op = "="
        elif ge:
            op = ">="
        elif le:
            op = "<="
        elif gt:
            op = ">"
        elif lt:
            op = "<"
        if op in (">", "<") and "or equal" in text:
            op += "="
        if op is None:
            return None, None
        m = re.search(r"(\d+)", text)
        if not m:
            return None, None
        return op, int(m.group(1))

    def _build_demographic_clause(self, term: str, details: str) -> Tuple[str, Dict[str, Any]]:
        """
        Build SQL for demographic criterion

        Returns:
            Tuple of (SQL condition string, parameters dict)
        """
        # Normalize inputs for matching
        term_lower = term.lower().strip() if term else ""
        details_lower = details.lower().strip() if details else ""

        # Parse age criteria. The LLM extractor emits details in mixed
        # forms — symbolic ("> 18"), natural-language ("greater than 18
        # years", "above 18", "over 65"), or range ("between 40 and 65").
        # Normalize all to a comparison op + integer age, or BETWEEN + (lo, hi).
        if "age" in term_lower:
            op, age_value = self._parse_age_details(details)
            if op is None:
                logger.warning("Could not parse the details of an age criterion")
                return "", {}
            self._has_age_filter = True
            # birth_date is materialized as text (FHIR transpiler default);
            # cast to date so AGE() accepts it.
            if op == "BETWEEN":
                # Issue #51 fix: range-shaped age criteria. The LLM emits
                # 'between X and Y' per the medical-concepts prompt; emit
                # an inclusive SQL BETWEEN predicate.
                lo, hi = age_value
                lo_param = self._get_param_name("age_lo")
                hi_param = self._get_param_name("age_hi")
                params = {lo_param: lo, hi_param: hi}
                sql = (
                    f"EXTRACT(YEAR FROM AGE(CURRENT_DATE, p.birth_date::date)) "
                    f"BETWEEN :{lo_param} AND :{hi_param}"
                )
                return sql, params
            if op in ("AND", "OR"):
                params, parts = {}, []
                for bound_op, bound_age in age_value:
                    name = self._get_param_name("age")
                    params[name] = bound_age
                    parts.append(
                        f"EXTRACT(YEAR FROM AGE(CURRENT_DATE, p.birth_date::date)) "
                        f"{bound_op} :{name}"
                    )
                return f"({f' {op} '.join(parts)})", params
            param_name = self._get_param_name("age")
            params = {param_name: age_value}
            sql = f"EXTRACT(YEAR FROM AGE(CURRENT_DATE, p.birth_date::date)) {op} :{param_name}"
            return sql, params

        # One value, never negated (ADR 0039): "not male" used to build male and
        # "male or female" female.
        gender_value = None
        if "male" in term_lower or "gender" in term_lower:
            text = f"{term_lower} {details_lower}"
            values = set(re.findall(r"\b(female|male)s?\b", text))
            if len(values) == 1 and not self._NEGATION.search(text):
                gender_value = values.pop()

        if gender_value:
            param_name = self._get_param_name("gender")
            params = {param_name: gender_value}
            sql = f"p.gender = :{param_name}"
            logger.info(f"✓ Generated gender filter with param {param_name}")
            return sql, params

        # If no match, log warning
        logger.warning("Could not build a demographic clause for a criterion")
        return "", {}

    def _build_lab_clause(self, lab_term: str, include: bool) -> Tuple[str, Dict[str, Any]]:
        """
        Build SQL for lab value criterion

        Returns:
            Tuple of (SQL condition string, parameters dict)
        """
        operator = "EXISTS" if include else "NOT EXISTS"
        param_name = self._get_param_name("lab")
        params = {param_name: f"%{lab_term}%"}

        observation_table = self._build_table_name(self.observation_table)
        col_match = " OR ".join(
            f"LOWER(o.{col}) LIKE LOWER(:{param_name})" for col in self.observation_text_columns
        )

        # nosec B608 - Table/column names from validated configuration, parameters are bound
        sql = f"""{operator} (
        SELECT 1 FROM {observation_table} o
        WHERE o.patient_id = p.{self.patient_id_column}
        AND ({col_match})
    )"""

        return sql, params

    def _build_exists_clause(
        self, table: str, text_columns: Tuple[str, ...], term: str, include: bool
    ) -> Tuple[str, Dict[str, Any]]:
        """EXISTS (or NOT EXISTS) a row of `table` for the patient whose text matches `term`."""
        operator = "EXISTS" if include else "NOT EXISTS"
        param_name = self._get_param_name("term")
        col_match = " OR ".join(f"LOWER(x.{col}) LIKE LOWER(:{param_name})" for col in text_columns)
        # nosec B608 - Table/column names from validated configuration, parameters are bound
        sql = f"""{operator} (
        SELECT 1 FROM {self._build_table_name(table)} x
        WHERE x.patient_id = p.{self.patient_id_column}
        AND ({col_match})
    )"""
        return sql, {param_name: f"%{term}%"}

    def _build_time_conditions(self, time_period: Dict) -> Tuple[List[str], Dict[str, Any]]:
        """
        Build time period filter conditions

        Returns:
            Tuple of (List of conditions, parameters dict)
        """
        conditions = []
        params = {}

        if time_period.get("start"):
            param_name = self._get_param_name("start_date")
            params[param_name] = time_period["start"]
            conditions.append(f"p.lastUpdated >= :{param_name}")

        if time_period.get("end"):
            param_name = self._get_param_name("end_date")
            params[param_name] = time_period["end"]
            conditions.append(f"p.lastUpdated <= :{param_name}")

        return conditions, params

    def generate_data_availability_query(
        self, data_element: str, time_period: Dict
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Generate query to check data availability

        Args:
            data_element: Type of data (e.g., 'clinical_notes', 'lab_results')
            time_period: Time period dict

        Returns:
            Tuple of (SQL query string, parameters dict)

        Security:
            Uses parameterized queries. Note: table/column names validated by hard-coded mapping.
        """
        # Reset parameter counter
        self._reset_param_counter()
        params = {}

        # Map data element to table/column (validated whitelist - no user input)
        table_mapping = {
            "clinical_notes": ("document_reference", "date"),
            "lab_results": ("observation", "effectiveDateTime"),
            "medications": ("medication_request", "authoredOn"),
        }

        table, date_field = table_mapping.get(data_element, ("observation", "effectiveDateTime"))

        time_filter = ""
        if time_period.get("start") and time_period.get("end"):
            start_param = self._get_param_name("start")
            end_param = self._get_param_name("end")
            params[start_param] = time_period["start"]
            params[end_param] = time_period["end"]
            time_filter = f"""
            AND {date_field} BETWEEN :{start_param}
                AND :{end_param}"""

        # Table and column names are from validated whitelist above
        # nosec B608 - Table/column names from validated whitelist, parameters are bound
        sql = f"""
SELECT
    COUNT(DISTINCT patient_id) as patients_with_data,
    (SELECT COUNT(DISTINCT id) FROM patient) as total_patients,
    COUNT(*) as total_records
FROM {table}
WHERE 1=1{time_filter}"""

        return sql, params
