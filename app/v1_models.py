"""Request and response models for the first-baton mobile API."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class GoogleLogin(StrictModel):
    id_token: str = Field(min_length=1, max_length=8192)
    device_id: UUID


class RefreshRequest(StrictModel):
    refresh_token: str = Field(min_length=1, max_length=8192)


class DeviceInput(StrictModel):
    platform: Literal['ios', 'android']
    push_token: str = Field(min_length=1, max_length=8192)
    earthquake_notifications: bool = False


class AccessInput(StrictModel):
    role: Literal['member', 'admin']
    status: Literal['active', 'disabled']
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=200)
