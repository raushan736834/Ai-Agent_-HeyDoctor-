"""Schemas for model-generated fields only. Application code owns actions and disclaimers."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from models.enum import IntentType

Short = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Entities(Output):
    specialty: Short | None = None
    doctor_name: Short | None = None
    date: Short | None = None
    time: Short | None = None


class IntentOutput(Output):
    intent: IntentType
    entities: Entities = Field(default_factory=Entities)


class KeywordOutput(Output):
    keyword: Short | None


class TriageOutput(Output):
    urgency: Literal["ROUTINE", "URGENT", "EMERGENCY"]
    recommended_specialty: Short
    advice: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]


class AnswerOutput(Output):
    answer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
