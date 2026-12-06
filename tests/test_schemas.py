"""Schema contract tests. Need pydantic: pip install -r requirements.txt"""
import pytest

from app.schemas import DOC_TYPES, Citation, RagAnswer, extraction_model

EXTRACTABLE = [s for s in DOC_TYPES.values() if s.model]


@pytest.mark.parametrize("spec", EXTRACTABLE, ids=lambda s: s.key)
def test_extraction_wrapper_schema(spec):
    schema = extraction_model(spec).model_json_schema()
    assert set(schema["properties"]) == {"data", "citations"}
    assert "$defs" in schema and "Citation" in schema["$defs"]


@pytest.mark.parametrize("spec", EXTRACTABLE, ids=lambda s: s.key)
def test_required_fields_exist_and_empty_model_validates(spec):
    assert all(r in spec.model.model_fields for r in spec.required)
    spec.model().model_dump(mode="json")                 # "nothing found" must be a valid document


def test_llm_contracts_validate():
    Citation(field_path="a", quote="q", page=1, line_start=1, line_end=1)
    assert RagAnswer(answerable=False).claims == []
