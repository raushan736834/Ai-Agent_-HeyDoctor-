"""Validated Spring DTOs and agent results. Only declared fields cross into chat."""

from datetime import date
from typing import Annotated, Generic, Literal, Self, TypeVar

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,255}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
LocalTime = Annotated[
    str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?$")
]
T = TypeVar("T")


class SpringModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        serialize_by_alias=True,
        strict=True,
        extra="ignore",
        hide_input_in_errors=True,
    )


class SpringResult(SpringModel, Generic[T]):
    """A successful Spring ApiResponse. HTTP 200 alone is insufficient."""

    success: bool
    data: T

    @field_validator("success")
    @classmethod
    def require_success(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Unsuccessful response")
        return value


class SpecialistInfo(SpringModel):
    specialist: Text


class DoctorInfo(SpringModel):
    doctor_id: Identifier
    first_name: Text
    last_name: str | None = None
    city: str | None = None
    specialist: str | None = Field(
        None,
        validation_alias=AliasChoices(
            AliasPath("professional", "specialization"), "specialist", "specialization"
        ),
    )
    consultation_fee: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = Field(
        None,
        validation_alias=AliasChoices(
            AliasPath("professional", "consultationFees"), "consultationFee"
        ),
    )
    experience: str | int | None = Field(
        None,
        validation_alias=AliasChoices(
            AliasPath("professional", "yearOfExp"), "experience"
        ),
    )
    clinic_name: str | None = Field(
        None,
        validation_alias=AliasChoices(
            AliasPath("clinicInfos", "clinicName"), "clinicName"
        ),
    )


class SlotInfo(SpringModel):
    slot_id: Identifier
    slot_time: LocalTime
    status: Literal["AVAILABLE", "BOOKED"]

    @property
    def available(self) -> bool:
        return self.status == "AVAILABLE"


class AppointmentInfo(SpringModel):
    appointment_id: Identifier
    doctor_id: Identifier
    doctor_name: Text
    appointment_date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    appointment_time: LocalTime
    status: Literal[
        "BOOKED",
        "RESCHEDULED",
        "CANCEL_PENDING",
        "PAYMENT_PENDING",
        "CANCELLED",
        "COMPLETED",
        "EXPIRED",
    ]
    specialization: str | None = Field(
        None, validation_alias=AliasChoices("specialization", "specialty")
    )
    consultation_fees: int | None = None
    year_of_exp: str | None = None
    clinic_address: str | None = None
    clinic_name: str | None = None
    payment_type: str | None = None
    rating: int | None = None
    review: str | None = None
    anonymous: bool | None = None

    @field_validator("appointment_date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value

    @computed_field
    @property
    def specialty(self) -> str | None:
        return self.specialization


class AppointmentPage(SpringModel):
    content: list[AppointmentInfo]
    total_elements: int = Field(ge=0)
    number: int | None = Field(None, ge=0)
    size: int | None = Field(None, ge=1, le=100)
    total_pages: int | None = Field(None, ge=0)
    last: bool | None = None

    @model_validator(mode="after")
    def check_count(self) -> Self:
        if len(self.content) > self.total_elements or (
            self.size and len(self.content) > self.size
        ):
            raise ValueError("Inconsistent appointment count")
        return self


class CancellationPolicy(SpringModel):
    eligible: bool


class CancellationResult(SpringModel):
    appointment_id: Identifier
    status: Literal["CANCEL_PENDING", "CANCELLED"]


class CheckoutResult(SpringModel):
    action: Literal["CHECKOUT"] = "CHECKOUT"
    slot_id: Identifier
    doctor_id: Identifier
    booking_confirmed: Literal[False] = Field(False, alias="booking_confirmed")


class SymptomAnalysisResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)
    urgency: Literal["ROUTINE", "URGENT", "EMERGENCY"]
    recommended_specialty: Text
    advice: Text
    disclaimer: Text
