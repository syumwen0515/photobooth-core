"""所有 API 的 request body 模型（Pydantic）。"""

from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app import config


class NgrokStartRequest(BaseModel):
    port: Optional[int] = None


class LoginRequest(BaseModel):
    username: str
    password: str


class AddAccountRequest(BaseModel):
    username: str
    password: str


class StepUpFields(BaseModel):
    """再次驗證的第二步；沒有開啟兩步驟驗證的子帳號可以不帶。缺少密碼或驗證碼時由 step_up 說明。"""
    code: str = Field(default="", max_length=64)


class PasswordConfirmRequest(StepUpFields):
    password: str = Field(min_length=1, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class StepUpRequest(PasswordConfirmRequest):
    scope: Literal["accounts", "connections", "reissue", "pickup-extend"]


class ChangePasswordRequest(StepUpFields):
    username: str
    new_password: str
    # 操作者自己目前的密碼（改自己或 admin 重設他人密碼都需要），防止被盜用的 session 直接換掉密碼
    current_password: str = Field(min_length=1, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class CodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class SecondFactorRequest(BaseModel):
    """驗證碼或復原碼擇一。"""
    code: str = Field(default="", max_length=64)
    recovery_code: str = Field(default="", max_length=64)


class MfaConfirmRequest(SecondFactorRequest):
    password: str = Field(min_length=1, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class MfaResetRequest(MfaConfirmRequest):
    username: str


class SystemSettingsUpdateRequest(StepUpFields):
    # 值保留原始 JSON 型別，由 RuntimeSettings 嚴格驗證（不接受 "10" 或 true 當作整數）；null 代表恢復預設
    values: Dict[str, Any]
    # 變更 IP 白名單、信任來源或 CORS 時必填
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class LineConfigRequest(BaseModel):
    channel_secret: str
    channel_access_token: str


class IndexTextRequest(BaseModel):
    main_title: str
    subtitle: str
    middle_text: str
    font: str
    # 舊版後台沒有這個欄位時，沿用目前已儲存的設定
    snow_effect: Optional[Literal["auto", "on", "off"]] = None


class GallerySettingsRequest(StepUpFields):
    enabled: bool
    watermark_text: str
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)  # 開啟相簿時才需要


class AnnouncementSettingsRequest(BaseModel):
    enabled: bool
    content: str = Field(max_length=config.MAX_ANNOUNCEMENT_TEXT_LENGTH)


class BackupCreateRequest(PasswordConfirmRequest):
    include_sensitive: bool = False


class ResetRequest(PasswordConfirmRequest):
    # 要一起刪除的「還原前保留的資料」名稱（管理員在確認視窗看到的那幾份）
    delete_previous: List[str] = Field(default_factory=list, max_length=1000)


class BackupKeyFileRequest(BaseModel):
    content: str = Field(min_length=1, max_length=config.BACKUP_KEY_FILE_MAX_BYTES)


class SelfieSettingsRequest(BaseModel):
    enabled: bool
    # 沒有帶的欄位沿用目前已儲存的設定
    kiosk_idle_seconds: Optional[int] = Field(
        default=None, ge=config.SELFIE_KIOSK_IDLE_MIN_SECONDS, le=config.SELFIE_KIOSK_IDLE_MAX_SECONDS,
    )
    privacy_notice: Optional[str] = Field(default=None, max_length=config.SELFIE_PRIVACY_NOTICE_MAX_LENGTH)


class PhotoGalleryRequest(BaseModel):
    hidden: bool


class SlotItem(BaseModel):
    slot_id: int
    x: int
    y: int
    width: int
    height: int
    # under：照片墊在模板下方（從透明處露出）；over：照片蓋在模板上方
    layer: Optional[Literal["under", "over"]] = None
    # 第幾張照片（拍攝順序，從 1 起算）；同一個數字的槽位共用同一張照片
    photo: Optional[int] = None


class TemplateSlotsRequest(BaseModel):
    slots: List[SlotItem]
    mirror_rows: Optional[bool] = None


class TemplateUpdateRequest(BaseModel):
    name: Optional[str] = None
    slots: Optional[List[SlotItem]] = None
    mirror_rows: Optional[bool] = None
    visible: Optional[bool] = None


class TemplateOrderRequest(BaseModel):
    template_ids: List[str]


class PhotosDeleteRequest(PasswordConfirmRequest):
    filenames: List[str] = Field(min_length=1, max_length=config.INCOMING_DELETE_MAX)


class PickupTarget(BaseModel):
    """version 是畫面上看到的取件狀態版本；和現在不同時不執行。"""
    filename: str = Field(min_length=1, max_length=255)
    version: str = Field(min_length=1, max_length=64)


class PickupRevokeRequest(PickupTarget):
    hide_gallery: bool = Field(default=True, strict=True)


class PickupRevokeSelectedRequest(PasswordConfirmRequest):
    photos: List[PickupTarget] = Field(min_length=1, max_length=config.PICKUP_REVOKE_MAX)
    hide_gallery: bool = Field(default=True, strict=True)


UtcSeconds = Annotated[int, Field(strict=True, ge=0, le=100_000_000_000)]


class PickupTerms(BaseModel):
    """admin 明確指定的取件期限：until（UTC 秒），或 unlimited。兩者剛好一個，沒有預設值。"""
    unlimited: Literal[True, None] = None
    until: Optional[UtcSeconds] = None

    @model_validator(mode="after")
    def exactly_one(self) -> "PickupTerms":
        if (self.until is None) == (self.unlimited is None):
            raise ValueError("請指定取件期限，或選擇不限期限")
        return self


class PickupTermsFields(BaseModel):
    """無法確認原本期限的照片才需要；省略時，有這種照片就不執行。"""
    terms: Optional[PickupTerms] = None

    def chosen_terms(self) -> Optional[Dict[str, Optional[int]]]:
        return {"until": self.terms.until} if self.terms else None


class PickupStepUpFields(StepUpFields):
    """不一定需要再次驗證的操作：由伺服器依當下的狀態決定，需要時才附上密碼與驗證碼。"""
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class PickupReissueRequest(PickupStepUpFields, PickupTermsFields, PickupTarget):
    """目前可以取件的照片，10 分鐘內驗證過就不必附上密碼與驗證碼。整場停用後的補發要指定 terms。"""


class PickupSessionTimes(PickupStepUpFields):
    """結束時間是 UTC 秒；取件期限是結束時間加上寬限期。範圍由 pickup_sessions 再檢查。"""
    ends_at: UtcSeconds
    grace_hours: int = Field(strict=True, ge=0, le=config.PICKUP_GRACE_HOURS_MAX)


class PickupSessionCreateRequest(PickupSessionTimes):
    """request_id 由畫面產生，重送時相同，不會建立兩個場次。intake 是畫面上看到的收件方式版本。"""
    name: str = Field(min_length=1, max_length=config.PICKUP_SESSION_NAME_MAX)
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    intake: str = Field(min_length=1, max_length=64)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value or not value.isprintable():
            raise ValueError("場次名稱不正確")
        return value


class PickupSessionTarget(BaseModel):
    session_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    version: int = Field(strict=True, ge=1)


class PickupSessionChangeRequest(PickupSessionTimes, PickupSessionTarget):
    """confirm_expire：已經看過會立刻過期的張數。"""
    confirm_expire: bool = Field(default=False, strict=True)


class PickupSessionRevokeRequest(PasswordConfirmRequest, PickupSessionTarget):
    pass


class PickupMoveRequest(PickupStepUpFields):
    """session_id 是目標場次，或 unlimited；version 是畫面上看到的場次版本。"""
    photos: List[PickupTarget] = Field(min_length=1, max_length=config.PICKUP_MOVE_MAX)
    session_id: str = Field(pattern=r"^([0-9a-f]{16}|unlimited)$")
    version: int = Field(default=1, strict=True, ge=1)


class PickupLimitRequest(PickupStepUpFields, PickupTarget):
    until: UtcSeconds


class PickupClockRequest(PasswordConfirmRequest):
    """畫面上看到的異常，以及確認之後會過期的張數。"""
    problem: Literal["behind", "ahead", "rebuilt"]
    expiring: int = Field(strict=True, ge=0)


class PickupOpenRequest(PasswordConfirmRequest, PickupTermsFields):
    """token 代表管理員看到的那些照片；和現在不同時不開放。filenames 省略代表全部可以開放的。"""
    filenames: Optional[List[str]] = Field(default=None, min_length=1, max_length=config.INCOMING_DELETE_MAX)
    token: str = Field(min_length=1, max_length=64)


class PickupUpgradeRequest(PasswordConfirmRequest, PickupTermsFields):
    token: str = Field(min_length=1, max_length=64)


class PickupIntakeRequest(PasswordConfirmRequest):
    """限時場次由 PickupSessionCreateRequest 建立。version 是畫面上看到的收件方式。"""
    policy: Literal["unlimited"]
    version: Optional[str] = Field(default=None, max_length=64)


class PickupReplacementRequest(PasswordConfirmRequest):
    """same：是原照片的後製修正版；否則是另一張照片。revision 是管理員看到的那一個檔案內容。"""
    filename: str = Field(min_length=1, max_length=255)
    revision: str = Field(pattern=r"^\d{1,20}(-\d{1,20}){2}$")
    same: bool = Field(strict=True)


class NgrokTokenRequest(BaseModel):
    auth_token: str


class NgrokDomainRequest(BaseModel):
    domain: str = ""


class NgrokTrafficPolicyRequest(BaseModel):
    yaml: str = Field(default="", max_length=config.NGROK_TRAFFIC_POLICY_MAX_BYTES)


class NgrokTrafficPolicySaveRequest(NgrokTrafficPolicyRequest, StepUpFields):
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class EventModeRequest(StepUpFields):
    minutes: int = Field(
        default=config.TUNNEL_EVENT_DEFAULT_MINUTES, strict=True,
        ge=config.TUNNEL_EVENT_MIN_MINUTES, le=config.TUNNEL_EVENT_MAX_MINUTES,
    )
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class LeftoverConfirmRequest(StepUpFields):
    """確認無法辨認或屬於另一份安裝的舊通道程序；leftover_state 是畫面上看到的狀態。"""
    leftover_state: str = Field(pattern=r"^[0-9a-f]{64}$")
    password: Optional[str] = Field(default=None, max_length=config.PASSWORD_INPUT_MAX_LENGTH)


class TunnelExceptionStartRequest(LeftoverConfirmRequest):
    provider: Literal["ngrok", "cloudflare"]


class CloudflareConfigRequest(BaseModel):
    mode: Literal["quick", "token"] = "quick"
    token: str = Field(default="", max_length=config.CLOUDFLARE_TOKEN_INPUT_MAX_LENGTH)   # 空字串 = 沿用已儲存的 Token
    hostname: str = Field(default="", max_length=config.CLOUDFLARE_HOSTNAME_INPUT_MAX_LENGTH)
