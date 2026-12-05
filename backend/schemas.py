from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ModelPullRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)


class ModelPullJobResponse(BaseModel):
    id: str
    runtime: str
    model: str
    status: Literal["queued", "downloading", "completed", "failed", "cancelled", "interrupted"]
    progress: float
    completed_bytes: int
    total_bytes: int | None = None
    message: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None


class ActivePullJobsResponse(BaseModel):
    active_job: ModelPullJobResponse | None = None
    jobs: list[ModelPullJobResponse]
    count: int


class ModelDeleteRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)


class RegistryModelRequest(BaseModel):
    canonical_name: str = Field(min_length=1, max_length=300)
    display_name: str = Field(min_length=1, max_length=200)
    source: str = Field(default="local", min_length=1, max_length=100)
    model_format: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    metadata: dict[str, object] = Field(default_factory=dict)


class ChatMessageItem(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str = Field(min_length=1, max_length=20000)

    @field_validator("content")
    @classmethod
    def validate_content_not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Message content cannot be empty or whitespace-only.")
        return v.strip()


class ChatRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    message: str | None = Field(default=None, max_length=20000)
    messages: list[ChatMessageItem] | None = Field(
        default=None, min_length=1, max_length=100
    )
    system_prompt: str = Field(default="", max_length=5000)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=8192)

    # Optional persistence & idempotency identifiers (Task 106 Phase 2B)
    conversation_id: str | None = Field(default=None, max_length=200)
    operation_id: str | None = Field(default=None, max_length=200)
    retry_user_message_id: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_payload(self) -> "ChatRequest":
        has_single = self.message is not None
        has_multi = self.messages is not None

        if has_single and has_multi:
            raise ValueError("Specify either 'message' or 'messages', but not both.")
        if not has_single and not has_multi:
            raise ValueError("Either 'message' or 'messages' must be provided.")

        if has_single:
            if not self.message.strip():
                raise ValueError("Message cannot be empty or whitespace-only.")

        if has_multi:
            total_chars = sum(len(m.content) for m in self.messages)
            if total_chars > 100000:
                raise ValueError(
                    f"Total conversation content exceeds limit of 100,000 characters (got {total_chars})."
                )

        # Persistence identifier combinations
        if self.conversation_id is not None and self.operation_id is None:
            raise ValueError("operation_id is required when conversation_id is provided.")
        if self.operation_id is not None and self.conversation_id is None:
            raise ValueError("conversation_id is required when operation_id is provided.")
        if self.retry_user_message_id is not None and (
            self.conversation_id is None or self.operation_id is None
        ):
            raise ValueError(
                "conversation_id and operation_id are required when retry_user_message_id is provided."
            )

        return self


# --- Conversation Session Schemas (Task 106 Phase 2B) ---

class ConversationCreateRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=200)

    @field_validator("title")
    @classmethod
    def validate_title_optional(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            return None
        return v.strip() if v else None


class ConversationUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def validate_title_not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Conversation title cannot be empty or whitespace-only.")
        return v.strip()


class ConversationResponse(BaseModel):
    id: str
    model: str
    title: str
    title_source: str = "default"
    created_at: str
    updated_at: str


class MessageResponse(BaseModel):
    id: str
    conversation_id: str
    role: Literal["user", "assistant", "system"]
    content: str
    status: Literal["streaming", "completed", "cancelled", "error"]
    sequence_number: int
    created_at: str
    updated_at: str


class ConversationDetailResponse(BaseModel):
    id: str
    model: str
    title: str
    title_source: str = "default"
    created_at: str
    updated_at: str
    messages: list[MessageResponse]


class OperationCancelResponse(BaseModel):
    cancelled: bool = True
    operation_id: str
    status: str = "cancelled"


class RuntimeCapabilitiesSchema(BaseModel):
    supports_chat: bool = False
    supports_chat_stream: bool = False
    can_list_models: bool = False
    can_pull_models: bool = False
    can_delete_models: bool = False
    has_byte_progress: bool = False


class RuntimeStatusResponse(BaseModel):
    runtime: str
    status: Literal["connected", "disconnected"]
    model_count: int
    message: str | None = None
    capabilities: RuntimeCapabilitiesSchema = Field(default_factory=RuntimeCapabilitiesSchema)


# --- Runtime Settings Schemas (Milestone 107 Phase 107A) ---

class RuntimeSettingsBase(BaseModel):
    runtime_type: str = Field(default="ollama", max_length=50)
    base_url: str = Field(min_length=1, max_length=500)
    connect_timeout_seconds: float = Field(default=5.0, ge=0.1, le=60.0)
    request_timeout_seconds: float = Field(default=180.0, ge=1.0, le=600.0)

    @field_validator("runtime_type")
    @classmethod
    def validate_runtime_type(cls, v: str) -> str:
        from runtimes.registry import get_supported_runtime_types, is_supported_runtime
        clean = v.strip().lower()
        if not is_supported_runtime(clean):
            supported = ", ".join(sorted(f"'{r}'" for r in get_supported_runtime_types()))
            raise ValueError(f"Unsupported runtime type: '{v}'. Supported runtime types are: {supported}.")
        return clean

    @field_validator("base_url")
    @classmethod
    def validate_and_normalize_url(cls, v: str) -> str:
        from config import normalize_runtime_url
        return normalize_runtime_url(v)


class RuntimeSettingsUpdateRequest(RuntimeSettingsBase):
    pass


class RuntimeSettingsTestRequest(RuntimeSettingsBase):
    pass


DestinationClass = Literal["local", "private_network", "public_remote"]


class RuntimeSettingsTestResponse(BaseModel):
    connected: bool
    latency_ms: float | None = None
    diagnostic: str | None = None
    normalized_base_url: str
    destination_class: DestinationClass | None = None
    error_code: str | None = None


class SupportedRuntimeItem(BaseModel):
    runtime_type: str
    default_base_url: str


class RuntimeSettingsResponse(RuntimeSettingsBase):
    config_source: str = "default"  # "default", "saved", "error"
    connected: bool = False
    latency_ms: float | None = None
    diagnostic: str | None = None
    destination_class: DestinationClass | None = None
    supported_runtimes: list[SupportedRuntimeItem] = Field(default_factory=list)


# --- Authentication Schemas (Milestone 113 Phase 113C) ---


class AuthStatusResponse(BaseModel):
    authenticated: bool
    auth_method: Literal["bearer", "session"] | None = None


class AuthSessionRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class AuthSessionResponse(BaseModel):
    authenticated: bool = True
    expires_in: int


class AuthLogoutResponse(BaseModel):
    authenticated: bool = False
    revoked: bool = True
    scope: Literal["all_sessions"] = "all_sessions"


class AuthRotateRequest(BaseModel):
    current_token: str = Field(min_length=1, max_length=512)


class AuthRotateResponse(BaseModel):
    rotated: bool = True
    new_token: str
    sessions_revoked: bool = True
