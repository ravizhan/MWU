import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

DocumentContent = str | list[str]
PipelineOverride = dict[str, Any]
PresetOptionValue = str | list[str] | dict[str, str]

# MaaFramework 的整型方法编码（interface.json 中以字符串书写）
SCREENCAP_METHOD_INTS: dict[str, int] = {
    "GDI": 1,
    "FramePool": 2,
    "DXGI_DesktopDup": 4,
    "DXGI_DesktopDup_Window": 8,
    "PrintWindow": 16,
    "ScreenDC": 32,
    "Foreground": 8 | 32,  # DXGI_DesktopDup_Window | ScreenDC
    "Background": 2 | 16,  # FramePool | PrintWindow
}

INPUT_METHOD_INTS: dict[str, int] = {
    "Seize": 1,
    "SendMessage": 2,
    "PostMessage": 4,
    "LegacyEvent": 8,
    "SendMessageWithCursorPos": 32,
    "PostMessageWithCursorPos": 64,
    "SendMessageWithWindowPos": 128,
    "PostMessageWithWindowPos": 256,
    "Interception": 512,
    "AnchoredTouch": 1024,
}

GAMEPAD_TYPE_INTS: dict[str, int] = {"Xbox360": 0, "DualShock4": 1, "DS4": 1}

IOS_SCREENCAP_METHOD_INTS: dict[str, int] = {"Stream": 1, "ScreenshotService": 2}
IOS_CONNECTION_METHOD_INTS: dict[str, int] = {"Auto": 0, "USB": 1, "WiFi": 2}


def validate_regex(v: Any, info: ValidationInfo) -> Any:
    if v is None or isinstance(v, re.Pattern):
        return v
    try:
        return re.compile(v)
    except (re.error, TypeError) as exc:
        raise ValueError(f"{info.field_name} 无法编译为正则表达式") from exc


def _pipeline_override_contains_attach_option(value: Any, option_name: str) -> bool:
    if isinstance(value, dict):
        attach_value = value.get("attach")
        if isinstance(attach_value, dict) and option_name in attach_value:
            return True
        for nested_value in value.values():
            if _pipeline_override_contains_attach_option(nested_value, option_name):
                return True
        return False
    if isinstance(value, list):
        return any(
            _pipeline_override_contains_attach_option(item, option_name)
            for item in value
        )
    return False


class AdbController(BaseModel):
    """Adb 控制器配置，V2 协议中 input/screencap 由 MaaFramework 自动检测"""

    model_config = ConfigDict(extra="allow")


class Win32Controller(BaseModel):
    class_regex: re.Pattern | None = None
    window_regex: re.Pattern | None = None
    mouse: (
        Literal[
            "Seize",
            "SendMessage",
            "PostMessage",
            "LegacyEvent",
            "SendMessageWithCursorPos",
            "PostMessageWithCursorPos",
            "SendMessageWithWindowPos",
            "PostMessageWithWindowPos",
            "Interception",
            "AnchoredTouch",
        ]
        | None
    ) = None
    keyboard: (
        Literal[
            "Seize",
            "SendMessage",
            "PostMessage",
            "LegacyEvent",
            "SendMessageWithCursorPos",
            "PostMessageWithCursorPos",
            "SendMessageWithWindowPos",
            "PostMessageWithWindowPos",
            "Interception",
        ]
        | None
    ) = None
    screencap: (
        Literal[
            "GDI",
            "FramePool",
            "DXGI_DesktopDup",
            "DXGI_DesktopDup_Window",
            "PrintWindow",
            "ScreenDC",
            "Foreground",
            "Background",
        ]
        | None
    ) = None

    @field_validator("class_regex", "window_regex", mode="before")
    @classmethod
    def check_regex(cls, v: Any, info: ValidationInfo):
        return validate_regex(v, info)


class PlayCoverController(BaseModel):
    """PlayCover 控制器配置（仅 macOS）"""

    uuid: str | None = None


class IOSController(BaseModel):
    """iOS 真机控制器配置，经由已运行的 xdb Server 连接"""

    udid: str | None = None
    connection: Literal["Auto", "USB", "WiFi"] | None = "Auto"
    config: dict[str, Any] | None = None
    screencap: str | None = None

    @field_validator("screencap")
    @classmethod
    def check_screencap(cls, v: str | None) -> str | None:
        if v is not None:
            ios_screencap_methods(v)
        return v


def ios_screencap_methods(value: str | None) -> int | None:
    """`Stream|ScreenshotService`（`|` 或 `,` 分隔）转为位掩码；未设置返回 None。"""
    if value is None:
        return None
    names = [name.strip() for name in re.split(r"[|,]", value) if name.strip()]
    if not names:
        raise ValueError("ios.screencap 不能为空")
    methods = 0
    for name in names:
        methods |= _method_int(IOS_SCREENCAP_METHOD_INTS, name, "ios.screencap")
    return methods


class MacOSController(BaseModel):
    """MacOS 控制器配置"""

    title_regex: re.Pattern | None = None
    input: Literal["GlobalEvent", "PostToPid"] | None = None
    screencap: Literal["ScreenCaptureKit"] | None = None

    @field_validator("title_regex", mode="before")
    @classmethod
    def check_regex(cls, v: Any, info: ValidationInfo):
        return validate_regex(v, info)


class LinuxController(BaseModel):
    """Linux 控制器配置（仅 Linux）"""

    input: Literal["Wlr", "UInput", "Libei"] | None = None
    screencap: Literal["Wlr", "ExtImage", "PipeWire", "Weston"] | None = None
    wlr_socket_path: str | None = None
    pipewire_source: Literal["Gamescope", "Portal"] | None = "Gamescope"
    use_win32_vk_code: bool | None = False

    @model_validator(mode="after")
    def check_supported_combination(self):
        input_method = self.input or "Wlr"
        screencap = self.screencap or "Wlr"
        pipewire_source = self.pipewire_source or "Gamescope"
        if input_method == "Libei" and (
            screencap != "PipeWire" or pipewire_source != "Gamescope"
        ):
            raise ValueError(
                "input=Libei 需要 screencap=PipeWire 且 pipewire_source=Gamescope"
            )
        return self


class GamepadController(BaseModel):
    """虚拟游戏手柄控制器配置（仅 Windows）"""

    class_regex: re.Pattern | None = None
    window_regex: re.Pattern | None = None
    gamepad_type: Literal["Xbox360", "DualShock4", "DS4"] | None = "Xbox360"
    screencap: (
        Literal[
            "GDI",
            "FramePool",
            "DXGI_DesktopDup",
            "DXGI_DesktopDup_Window",
            "PrintWindow",
            "ScreenDC",
        ]
        | None
    ) = None

    @field_validator("class_regex", "window_regex", mode="before")
    @classmethod
    def check_regex(cls, v: Any, info: ValidationInfo):
        return validate_regex(v, info)


class CustomController(BaseModel):
    library: str = Field(min_length=1)
    config: dict[str, Any] | None = None


class Controller(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    type: Literal[
        "Adb", "IOS", "Win32", "MacOS", "PlayCover", "Linux", "Gamepad", "Custom"
    ]
    display_short_side: PositiveInt | None = 720
    display_long_side: PositiveInt | None = None
    display_expand: tuple[PositiveInt, PositiveInt] | None = None
    display_raw: bool | None = False
    permission_required: bool | None = False
    attach_resource_path: list[str] | None = None
    option: list[str] | None = None
    adb: AdbController | None = None
    ios: IOSController | None = None
    win32: Win32Controller | None = None
    macos: MacOSController | None = None
    playcover: PlayCoverController | None = None
    linux: LinuxController | None = None
    gamepad: GamepadController | None = None
    custom: CustomController | None = None

    @model_validator(mode="after")
    def check_display_fields_mutual_exclusive(self):
        # 检查是否设置了多个互斥字段（非默认值）
        fields_set = []
        if self.display_short_side is not None and self.display_short_side != 720:
            fields_set.append("display_short_side")
        if self.display_long_side is not None:
            fields_set.append("display_long_side")
        if self.display_expand is not None:
            fields_set.append("display_expand")
        if self.display_raw is True:
            fields_set.append("display_raw")
        if len(fields_set) > 1:
            raise ValueError(
                "display_short_side、display_long_side、display_expand 和 display_raw 必须互斥"
            )
        return self


def _method_int(mapping: dict[str, int], value: str, field: str) -> int:
    try:
        return mapping[value]
    except KeyError:
        raise ValueError(f"无效的 {field} 方法: {value}") from None


def _optional_method_int(
    mapping: dict[str, int], value: str | None, field: str
) -> int | None:
    return None if value is None else _method_int(mapping, value, field)


def controller_method_ints(
    controller: "Controller | Win32Controller | GamepadController",
) -> dict[str, int | None]:
    """将控制器的字符串方法名转换为 MaaFramework 的整型编码。

    Win32 → ``screencap`` / ``mouse`` / ``keyboard``；Gamepad →
    ``screencap`` / ``gamepad_type``；其它类型返回空字典。未设置的字段为 None。
    """
    win32 = controller if isinstance(controller, Win32Controller) else None
    if win32 is None and isinstance(controller, Controller):
        win32 = controller.win32
    if isinstance(win32, Win32Controller):
        return {
            "screencap": _optional_method_int(
                SCREENCAP_METHOD_INTS, win32.screencap, "screencap"
            ),
            "mouse": _optional_method_int(INPUT_METHOD_INTS, win32.mouse, "mouse"),
            "keyboard": _optional_method_int(
                INPUT_METHOD_INTS, win32.keyboard, "keyboard"
            ),
        }

    gamepad = controller if isinstance(controller, GamepadController) else None
    if gamepad is None and isinstance(controller, Controller):
        gamepad = controller.gamepad
    if isinstance(gamepad, GamepadController):
        return {
            "screencap": _optional_method_int(
                SCREENCAP_METHOD_INTS, gamepad.screencap, "screencap"
            ),
            "gamepad_type": _optional_method_int(
                GAMEPAD_TYPE_INTS, gamepad.gamepad_type, "gamepad_type"
            ),
        }

    return {}


class Resource(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    path: list[str]
    controller: list[str] | None = None
    option: list[str] | None = None
    hash: str | None = Field(None, min_length=1)


class Agent(BaseModel):
    child_exec: str
    child_args: list[str] | None = None
    identifier: str | None = None
    embedded: bool | None = True


class Task(BaseModel):
    name: str
    label: str | None = None
    entry: str
    default_check: bool | None = False
    description: str | None = None
    doc: DocumentContent | None = None
    desc: DocumentContent | None = None
    icon: str | None = None
    group: list[str] | None = None
    resource: list[str] | None = None
    controller: list[str] | None = None
    pipeline_override: PipelineOverride | None = None
    option: list[str] | None = None


class Pretask(BaseModel):
    resource: list[str] | None = None
    controller: list[str] | None = None
    exec: str
    args: list[str] | None = None
    name: str | None = None
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    option: list[str] | None = None

    @property
    def key(self) -> str:
        """规范允许省略 name；此时以 JSON 数组形式的完整命令行作为标识，空格拼接会让
        args ["a b"] 与 ["a", "b"] 混同。须与前端 pretaskKey 输出逐字一致。"""
        return self.name or json.dumps(
            [self.exec, *(self.args or [])], ensure_ascii=False, separators=(",", ":")
        )


class Group(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    default_expand: bool | None = True


class SettingSection(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    option: list[str] | None = None
    default_expand: bool | None = True


class OptionCase(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    option: list[str] | None = None
    pipeline_override: PipelineOverride | None = None


class InputCase(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    default: str | None = None
    input_type: Literal["text", "file", "directory"] | None = "text"
    pipeline_type: Literal["string", "int", "bool"] | None = None
    verify: str | None = None
    pattern_msg: str | None = None
    password: bool | None = False

    @model_validator(mode="after")
    def check_password_default(self):
        if self.password and self.default is not None:
            raise ValueError(f"输入项 {self.name} 为 password 时不能设置 default")
        return self

    @model_validator(mode="after")
    def check_path_pipeline_type(self):
        # 路径值会在运行时拼成绝对路径，无法再按 int/bool 转换
        if self.input_type in {"file", "directory"} and self.pipeline_type not in {
            None,
            "string",
        }:
            raise ValueError(
                f"输入项 {self.name} 的 input_type 为 {self.input_type} 时 pipeline_type 只能是 string"
            )
        return self

    def runtime_value(self, value: str, project_dir: Path) -> str:
        """file/directory 输入在配置里保存项目目录相对路径，运行时交给 pipeline 与
        pretask 的是绝对路径；agent 的 cwd 不一定是项目目录，相对路径会产生歧义。"""
        if self.input_type not in {"file", "directory"} or not value.strip():
            return value
        path = Path(value)
        return value if path.is_absolute() else str(project_dir / path)


class HotkeyCase(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    default: str | None = None


class Option(BaseModel):
    type: Literal["select", "input", "checkbox", "switch", "scan_select", "hotkey"] = (
        "select"
    )
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    controller: list[str] | None = None
    resource: list[str] | None = None
    cases: list[OptionCase] | None = None
    inputs: list[InputCase] | None = None
    hotkeys: list[HotkeyCase] | None = None
    scan_dir: str | None = None
    scan_filter: str | None = None
    pipeline_override: PipelineOverride | None = None
    default_case: str | list[str] | None = None
    min_count: int | None = Field(None, ge=0)
    max_count: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def check_type_fields(self):
        if self.type == "select" and not self.cases:
            raise ValueError("当 type 为 select 时，cases 不能为空")
        if self.type == "switch":
            if not self.cases:
                raise ValueError("当 type 为 switch 时，cases 不能为空")
            if len(self.cases) != 2:
                raise ValueError("当 type 为 switch 时，cases 必须有且仅有 2 个元素")
        if self.type == "checkbox":
            if not self.cases:
                raise ValueError("当 type 为 checkbox 时，cases 不能为空")
            if self.default_case is not None and not isinstance(
                self.default_case, list
            ):
                raise ValueError(
                    "当 type 为 checkbox 时，default_case 必须为字符串数组"
                )
            self._check_checkbox_counts()
        elif self.min_count is not None or self.max_count is not None:
            raise ValueError("min_count / max_count 仅适用于 checkbox")
        if self.type == "input" and not self.inputs:
            raise ValueError("当 type 为 input 时，inputs 不能为空")
        if self.type == "hotkey" and not self.hotkeys:
            raise ValueError("当 type 为 hotkey 时，hotkeys 不能为空")
        if self.type == "scan_select":
            if not self.scan_dir:
                raise ValueError("当 type 为 scan_select 时，scan_dir 不能为空")
            if not self.scan_filter:
                raise ValueError("当 type 为 scan_select 时，scan_filter 不能为空")
            if not self.pipeline_override:
                raise ValueError(
                    "当 type 为 scan_select 时，pipeline_override 不能为空"
                )
        if (
            self.type in {"select", "switch", "scan_select"}
            and self.default_case is not None
            and not isinstance(self.default_case, str)
        ):
            raise ValueError(
                "当 type 为 select、switch 或 scan_select 时，default_case 必须为字符串"
            )
        return self

    def _check_checkbox_counts(self) -> None:
        min_count = self.min_count or 0
        case_count = len(self.cases or [])
        if self.max_count is not None and self.max_count < min_count:
            raise ValueError("checkbox 的 max_count 不能小于 min_count")
        if min_count > case_count or (
            self.max_count is not None and self.max_count > case_count
        ):
            raise ValueError("checkbox 的 min_count / max_count 不能大于 cases 数量")
        # 低于 min_count 的默认值允许加载，由启动前校验拦截（PI 规范）
        if self.max_count is not None and len(set(self.default_case or [])) > (
            self.max_count
        ):
            raise ValueError("checkbox 的 default_case 数量不能大于 max_count")


class PresetTask(BaseModel):
    name: str
    enabled: bool | None = True
    option: dict[str, PresetOptionValue] | None = None


class PresetPretask(BaseModel):
    name: str
    enabled: bool | None = True
    option: dict[str, PresetOptionValue] | None = None


class Preset(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    controller: list[str] | None = None
    task: list[PresetTask] | None = None
    pretask: list[PresetPretask] | None = None


class SentryTelemetry(BaseModel):
    dsn: str
    tracing: bool | None = None
    traces_sample_rate: float | None = Field(None, ge=0, le=1)
    failure_attachments_sample_rate: float | None = Field(None, ge=0, le=1)
    environment: str | None = None


class Telemetry(BaseModel):
    sentry: SentryTelemetry | None = None


class InterfaceModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    interface_version: Literal[2]
    languages: dict[str, str] | None = None
    name: str
    label: str | None = None
    title: str | None = None
    icon: str | None = None
    mirrorchyan_rid: str | None = None
    mirrorchyan_multiplatform: bool | None = None
    github: str | None = None
    version: str | None = None
    contact: str | None = None
    license: str | None = None
    welcome: str | list[str] | None = None
    description: str | None = None
    telemetry: Telemetry | None = None
    controller: list[Controller]
    resource: list[Resource]
    group: list[Group] | None = None
    agent: Agent | list[Agent] | None = None
    task: list[Task] | None = None
    pretask: Pretask | list[Pretask] | None = None
    option: dict[str, Option] | None = None
    global_option: list[str] | None = None
    setting: list[SettingSection] | None = None
    import_: list[str] | None = Field(None, alias="import")
    preset: list[Preset] | None = None

    @model_validator(mode="after")
    def set_variable_if_none(self):
        if self.label is None:
            self.label = self.name
        return self

    @field_validator("welcome")
    @classmethod
    def check_welcome(cls, value: str | list[str] | None) -> str | list[str] | None:
        if value is None:
            return value
        if isinstance(value, str):
            if not value.strip():
                raise ValueError("welcome 不能包含空字符串")
            return value
        if not value:
            raise ValueError("welcome 数组不能为空")
        if any(not item.strip() for item in value):
            raise ValueError("welcome 不能包含空字符串")
        return value

    @model_validator(mode="after")
    def check_scan_select_pipeline_override_placeholder(self):
        if not self.option:
            return self

        for option_name, option in self.option.items():
            if option.type != "scan_select" or option.pipeline_override is None:
                continue

            if not _pipeline_override_contains_attach_option(
                option.pipeline_override,
                option_name,
            ):
                raise ValueError(
                    f"scan_select 选项 {option_name} 的 pipeline_override 必须在任意层级的 attach 中至少包含一次键 {option_name}"
                )
        return self
