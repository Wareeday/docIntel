"""Pydantic schemas: the *contract* for extracted JSON, plus API models.

Add a new document type by writing a model and registering it in DOC_TYPES - nothing else changes.
All fields are optional so the model can say "not in the document" instead of guessing; `required`
lists the fields that must be present or the item goes to human review.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field, create_model


# ------------------------------------------------------------------ clinical note
class Diagnosis(BaseModel):
    description: str | None = Field(None, description="Diagnosis text exactly as written")
    icd10_code: str | None = Field(None, description="ICD-10 code if printed in the document, e.g. J18.9")


class Medication(BaseModel):
    name: str | None = None
    dose: str | None = Field(None, description="e.g. '250 mg'")
    route: str | None = Field(None, description="e.g. oral")
    frequency: str | None = Field(None, description="e.g. 'once daily'")


class Vitals(BaseModel):
    blood_pressure: str | None = Field(None, description="e.g. '148/92'")
    heart_rate_bpm: int | None = None
    temperature_f: float | None = None
    spo2_pct: int | None = None


class ClinicalNote(BaseModel):
    patient_name: str | None = None
    date_of_birth: date | None = None
    mrn: str | None = Field(None, description="Medical record number")
    encounter_date: date | None = None
    provider_name: str | None = None
    chief_complaint: str | None = Field(None, description="Copy the sentence verbatim")
    vitals: Vitals = Field(default_factory=Vitals)
    allergies: list[str] = Field(default_factory=list)
    diagnoses: list[Diagnosis] = Field(default_factory=list)
    medications: list[Medication] = Field(default_factory=list)
    plan: str | None = Field(None, description="Copy the plan text verbatim")


# ------------------------------------------------------------------ ACORD 25 certificate
class InsurancePolicy(BaseModel):
    insurer_name: str | None = None
    coverage_type: str | None = Field(None, description="e.g. Commercial General Liability")
    policy_number: str | None = None
    effective_date: date | None = None
    expiration_date: date | None = None
    each_occurrence_limit_usd: float | None = None
    general_aggregate_limit_usd: float | None = None


class AcordCertificate(BaseModel):
    certificate_date: date | None = None
    producer_name: str | None = Field(None, description="The insurance agency / broker (PRODUCER)")
    insured_name: str | None = None
    insured_address: str | None = None
    policies: list[InsurancePolicy] = Field(default_factory=list)
    certificate_holder: str | None = None
    description_of_operations: str | None = Field(None, description="Copy verbatim")


# ------------------------------------------------------------------ rebate contract
class RebateTier(BaseModel):
    min_volume: float | None = None
    max_volume: float | None = None
    rebate_pct: float | None = None


class RebateContract(BaseModel):
    contract_title: str | None = None
    effective_date: date | None = None
    expiration_date: date | None = None
    manufacturer_name: str | None = None
    customer_name: str | None = None
    rebate_type: str | None = Field(None, description="e.g. volume, market-share, flat")
    base_rebate_pct: float | None = Field(None, description="Headline rebate percentage as a number, e.g. 5.5")
    tiers: list[RebateTier] = Field(default_factory=list)
    payment_terms_days: int | None = None
    termination_notice_days: int | None = None
    auto_renew: bool | None = None
    governing_law: str | None = None


# ------------------------------------------------------------------ resume
class Experience(BaseModel):
    company: str | None = None
    title: str | None = None
    start_date: str | None = Field(None, description="As written, e.g. 'Mar 2022'")
    end_date: str | None = Field(None, description="As written, e.g. 'Present'")
    description: str | None = Field(None, description="Copy verbatim")


class Education(BaseModel):
    institution: str | None = None
    degree: str | None = None
    graduation_year: int | None = None


class Resume(BaseModel):
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    summary: str | None = Field(None, description="Copy verbatim")
    skills: list[str] = Field(default_factory=list)
    experience: list[Experience] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)


# ------------------------------------------------------------------ registry
class DocTypeSpec(NamedTuple):
    key: str
    label: str
    model: type[BaseModel] | None      # None = index for RAG only, no structured extraction
    required: tuple[str, ...] = ()


DOC_TYPES: dict[str, DocTypeSpec] = {s.key: s for s in [
    DocTypeSpec("clinical_note", "Clinical note", ClinicalNote, ("patient_name", "encounter_date")),
    DocTypeSpec("acord_certificate", "ACORD insurance certificate", AcordCertificate, ("insured_name", "producer_name")),
    DocTypeSpec("rebate_contract", "Rebate contract", RebateContract, ("customer_name", "manufacturer_name", "effective_date")),
    DocTypeSpec("resume", "Resume", Resume, ("full_name", "email")),
    DocTypeSpec("generic", "Other (search only)", None),
]}


# ------------------------------------------------------------------ LLM output contracts
class Citation(BaseModel):
    field_path: str = Field(description="Path of the value this supports, e.g. policy_number or policies[0].insurer_name or skills[2]")
    quote: str = Field(description="Short verbatim excerpt from the document containing the value, without [pX:lY] markers")
    page: int
    line_start: int
    line_end: int
    confidence: float = Field(0.5, ge=0, le=1, description="How sure you are the value is correct, 0 to 1")


def extraction_model(spec: DocTypeSpec) -> type[BaseModel]:
    return create_model(f"Extract{spec.model.__name__}", data=(spec.model, ...), citations=(list[Citation], ...))


class Claim(BaseModel):
    statement: str = Field(description="One factual statement that answers the question")
    source: str = Field(description="Source label from the passages, e.g. D1")
    page: int
    line_start: int
    line_end: int
    quote: str = Field(description="Verbatim excerpt from the passage that supports the statement")


class RagAnswer(BaseModel):
    answerable: bool = Field(description="False if the passages do not contain the answer")
    claims: list[Claim] = Field(default_factory=list)
    confidence: float = Field(0.5, ge=0, le=1)


# ------------------------------------------------------------------ API models
class DevTokenRequest(BaseModel):
    tenant: Literal["acme", "beta"] = "acme"
    role: Literal["member", "reviewer", "admin"] = "reviewer"
    user: str = Field("demo.user", max_length=80)


class ReviewResolve(BaseModel):
    action: Literal["approve", "correct", "reject"]
    value: Any = None
    note: str | None = Field(None, max_length=500)


class QueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    document_ids: list[str] | None = None
    top_k: int = Field(8, ge=1, le=20)
