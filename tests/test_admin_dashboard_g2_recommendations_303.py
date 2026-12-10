"""#303: the G2 (phenotype SQL) review card shows each recommendation's text.

phenotype_agent builds recommendations as `{"type", "suggestion"}` dicts. The card
printed the dict itself, so the reviewer read `{'type': 'broaden_criteria', ...}`. The
card runs for real through ``streamlit.testing``; all data is synthetic.
"""

from streamlit.testing.v1 import AppTest


def _render(data):
    from app.web_ui.admin_dashboard import display_sql_approval

    display_sql_approval(data)


def _info_texts(data):
    at = AppTest.from_function(_render, args=(data,), default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    return [i.value for i in at.info]


def _data(recommendations):
    return {
        "initial_request": "synthetic request",
        "phenotype_sql": "SELECT 1",
        "auto_feasibility_assessment": "not_feasible",
        "recommendations": recommendations,
    }


def _recommendations_card(texts):
    cards = [t for t in texts if t.startswith("**Recommendations**")]
    assert len(cards) == 1, texts
    return cards[0]


def test_dict_recommendations_render_their_suggestion_text():
    card = _recommendations_card(
        _info_texts(
            _data(
                [
                    {"type": "broaden_criteria", "suggestion": "Broaden the inclusion criteria"},
                    {"type": "extend_time_period", "suggestion": "Extend the time period"},
                ]
            )
        )
    )

    assert "- Broaden the inclusion criteria" in card
    assert "- Extend the time period" in card
    assert "broaden_criteria" not in card
    assert "{" not in card


def test_string_recommendations_still_render():
    card = _recommendations_card(_info_texts(_data(["Use a wider date range"])))

    assert "- Use a wider date range" in card
