import ctypes
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

from maa.controller import (
    AdbController,
    GamepadController,
    IOSController,
    LinuxController,
    MacOSController,
    PlayCoverController,
    Win32Controller,
)
from maa.define import (
    MaaIOSScreencapMethodEnum,
    MaaLinuxInputMethodEnum,
    MaaLinuxScreencapMethodEnum,
    MaaMacOSPermissionEnum,
)
from maa.toolkit import Toolkit

from backend.core.settings_io import (
    SETTINGS_LOCK,
    atomic_write_json,
    load_settings_model,
    read_settings_raw,
)
from backend.models.api import CustomDeviceCreate, DeviceModel
from backend.models.device_address import (
    DeviceType,
    try_canonicalize_runtime_device_address,
)
from backend.models.interface import (
    INPUT_METHOD_INTS,
    IOS_CONNECTION_METHOD_INTS,
    controller_method_ints,
    ios_screencap_methods,
)

if TYPE_CHECKING:
    from backend.maa_worker.worker import MaaWorker

_MACOS_SCREENCAP_METHODS = {"ScreenCaptureKit": 1}
_MACOS_INPUT_METHODS = {"GlobalEvent": 1, "PostToPid": 2}
_MACOS_PERMISSIONS = (
    (MaaMacOSPermissionEnum.ScreenCapture, "屏幕录制"),
    (MaaMacOSPermissionEnum.Accessibility, "辅助功能"),
)
# Portal 截图不需要选择具体目标，UInput 输入也不需要 socket，用占位地址表示这一设备
_LINUX_PORTAL_ADDRESS = "portal"
_UNSUPPORTED_REASON_TEXT = {
    "platform_not_supported": "当前操作系统不支持该控制器",
    "controller_config_missing": "控制器缺少必要的配置",
    "controller_not_supported": "不支持该控制器类型",
}


def _is_elevated() -> bool:
    if sys.platform == "win32":
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    return os.geteuid() == 0


def is_controller_supported(controller) -> tuple[bool, str]:
    match controller.type:
        case "Adb" | "IOS":
            return True, ""
        case "Win32":
            if sys.platform != "win32":
                return False, "platform_not_supported"
            if not controller.win32:
                return False, "controller_config_missing"
            return True, ""
        case "PlayCover":
            if sys.platform != "darwin":
                return False, "platform_not_supported"
            return True, ""
        case "MacOS":
            if sys.platform != "darwin":
                return False, "platform_not_supported"
            return True, ""
        case "Linux":
            if not sys.platform.startswith("linux"):
                return False, "platform_not_supported"
            return True, ""
        case "Gamepad":
            if sys.platform != "win32":
                return False, "platform_not_supported"
            if not controller.gamepad:
                return False, "controller_config_missing"
            return True, ""
        case _:
            return False, "controller_not_supported"


def _scan_device_address(device: dict[str, Any]) -> str | None:
    device_type = device.get("type")
    if device_type in ("Adb", "IOS", "PlayCover", "Linux"):
        return try_canonicalize_runtime_device_address(
            device_type, str(device.get("address", ""))
        )
    if device_type in ("Win32", "MacOS"):
        return try_canonicalize_runtime_device_address(
            device_type, str(device.get("hWnd", ""))
        )
    if device_type == "Gamepad":
        return try_canonicalize_runtime_device_address(
            device_type,
            f"{device.get('hWnd', 0)}|{device.get('gamepad_type', 0)}",
        )
    return None


def custom_record_to_device(record: dict[str, Any]) -> dict[str, Any]:
    """Rebuild a ConnectableDevice-like dict from a persisted custom record."""
    device_type = record.get("type")
    address = str(record.get("address", ""))

    if device_type == "Adb":
        return {
            "name": "",
            "type": "Adb",
            "adb_path": "",
            "address": address,
            "screencap_methods": 0,
            "input_methods": 0,
            "config": {},
        }
    if device_type in ("Win32", "MacOS"):
        return {
            "type": device_type,
            "hWnd": int(address),
            "class_name": "",
            "window_name": "",
            "screencap_methods": 0,
            "input_methods": 0,
        }
    if device_type == "Gamepad":
        hwnd_s, type_s = address.split("|", 1)
        return {
            "type": "Gamepad",
            "hWnd": int(hwnd_s),
            "class_name": "",
            "window_name": "",
            "screencap_methods": 0,
            "gamepad_type": int(type_s),
        }
    if device_type == "PlayCover":
        return {"type": "PlayCover", "address": address}
    return {"type": device_type, "address": address}


class DeviceService:
    def __init__(self, worker: "MaaWorker"):
        self.worker = worker
        # 手动连接与运行前连接可能并发，串行化状态检查、连接与状态写入
        self._connect_lock = threading.Lock()

    def _settings_path(self) -> Path:
        return self.worker.context.app_root / "config" / "settings.json"

    def _load_custom_devices(self) -> list[dict[str, Any]]:
        with SETTINGS_LOCK:
            return self._read_custom_devices(self._settings_path())

    @staticmethod
    def _read_custom_devices(path: Path) -> list[dict[str, Any]]:
        """读取并规范化 customDevices；单条记录损坏只跳过该条。调用方持 SETTINGS_LOCK。"""
        raw = read_settings_raw(path)
        panel = raw.get("panel")
        custom_list = panel.get("customDevices") if isinstance(panel, dict) else None
        if not isinstance(custom_list, list):
            return []

        records: list[dict[str, Any]] = []
        for item in custom_list:
            if not isinstance(item, dict):
                continue
            controller_name = str(item.get("controller_name", "")).strip()
            device_type = item.get("type")
            if not controller_name or device_type not in get_args(DeviceType):
                continue
            address = try_canonicalize_runtime_device_address(
                device_type, str(item.get("address", ""))
            )
            if address is None:
                continue
            records.append(
                {
                    "controller_name": controller_name,
                    "type": device_type,
                    "address": address,
                }
            )
        return records

    @staticmethod
    def _write_custom_devices(path: Path, records: list[dict[str, Any]]) -> None:
        """写入 customDevices，保留 settings.json 其余字段。调用方持 SETTINGS_LOCK。"""
        raw = read_settings_raw(path)
        panel = raw.get("panel")
        if not isinstance(panel, dict):
            panel = {}
        panel["customDevices"] = records
        raw["panel"] = panel
        atomic_write_json(path, raw)

    def add_custom_device(self, payload: CustomDeviceCreate) -> dict[str, Any]:
        controller = self.get_controller_definition(payload.controller_name)
        if controller is None:
            raise ValueError("未找到匹配的控制器配置")
        if controller.type != payload.type:
            raise ValueError("控制器类型不匹配")

        record = {
            "controller_name": payload.controller_name,
            "type": payload.type,
            "address": payload.address,
        }
        identity = (record["controller_name"], record["type"], record["address"])
        path = self._settings_path()
        with SETTINGS_LOCK:
            records = self._read_custom_devices(path)
            for existing in records:
                if (
                    existing["controller_name"],
                    existing["type"],
                    existing["address"],
                ) == identity:
                    return custom_record_to_device(existing)
            records.append(record)
            self._write_custom_devices(path, records)

        return custom_record_to_device(record)

    def _merge_custom_devices(
        self, controller_name: str, devices: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        seen: set[tuple[str, str, str]] = set()
        for device in devices:
            address = _scan_device_address(device)
            device_type = device.get("type")
            if address is None or not device_type:
                continue
            seen.add((controller_name, device_type, address))

        merged = list(devices)
        with SETTINGS_LOCK:
            custom_records = self._read_custom_devices(self._settings_path())
        for record in custom_records:
            if record["controller_name"] != controller_name:
                continue
            identity = (record["controller_name"], record["type"], record["address"])
            if identity in seen:
                continue  # scan wins on duplicate identity
            merged.append(custom_record_to_device(record))
            seen.add(identity)
        return merged

    def _load_resource_bundle(self, path: str) -> str:
        base = self.worker.context.interface_base_dir
        resolved = (base / path.replace("{PROJECT_DIR}", str(base))).resolve()
        if not self.worker.resource.post_bundle(str(resolved)).wait().succeeded:
            raise RuntimeError(f"资源加载失败: {resolved}")
        return str(resolved)

    def _append_controller_resource_paths(self, controller) -> list[str]:
        if controller is None or not controller.attach_resource_path:
            return []
        return [
            self._load_resource_bundle(path) for path in controller.attach_resource_path
        ]

    def _build_controller_display_labels(self) -> dict[str, str]:
        label_counts: dict[str, int] = {}
        base_labels: dict[str, str] = {}

        for controller in self.worker.interface.controller:
            base_label = controller.label or controller.name or controller.type
            base_labels[controller.name] = base_label
            label_counts[base_label] = label_counts.get(base_label, 0) + 1

        display_labels: dict[str, str] = {}
        for controller in self.worker.interface.controller:
            base_label = base_labels[controller.name]
            if label_counts[base_label] > 1:
                display_labels[controller.name] = f"{base_label}({controller.name})"
            else:
                display_labels[controller.name] = base_label
        return display_labels

    def get_controller_definition(self, controller_name: str | None):
        if not controller_name:
            return None
        return next(
            (
                controller
                for controller in self.worker.interface.controller
                if controller.name == controller_name
            ),
            None,
        )

    def get_current_resource_definition(self):
        resource_name = self.worker.device_state.current_resource_name
        if resource_name is None:
            return None
        return next(
            (
                item
                for item in self.worker.interface.resource
                if item.name == resource_name
            ),
            None,
        )

    def get_active_controller_definitions(self) -> list[Any]:
        controller = self.get_controller_definition(
            self.worker.device_state.controller_name
        )
        return [controller] if controller is not None else []

    def get_active_controller_names(self) -> set[str]:
        return {
            controller.name for controller in self.get_active_controller_definitions()
        }

    def build_device_capabilities(self) -> list[dict[str, Any]]:
        capabilities: list[dict[str, Any]] = []
        display_labels = self._build_controller_display_labels()
        for controller in self.worker.interface.controller:
            supported, reason = is_controller_supported(controller)
            capabilities.append(
                {
                    "name": controller.name,
                    "type": controller.type,
                    "label": controller.label or controller.name or controller.type,
                    "display_label": display_labels[controller.name],
                    "icon": controller.icon,
                    "enabled": supported,
                    "reason": "" if supported else reason,
                    "search_mode": "input"
                    if controller.type == "PlayCover"
                    else "select",
                    "default_address": "127.0.0.1:1717"
                    if controller.type == "PlayCover"
                    else "",
                    "needs_screen_size": controller.type == "Linux"
                    and controller.linux is not None
                    and controller.linux.input == "UInput",
                }
            )

        controller_order = [
            "Adb",
            "IOS",
            "Win32",
            "Gamepad",
            "MacOS",
            "PlayCover",
            "Linux",
        ]
        return sorted(
            capabilities,
            key=lambda item: (
                controller_order.index(item["type"])
                if item["type"] in controller_order
                else len(controller_order),
                item["display_label"],
            ),
        )

    def _find_devices_for_controller(self, controller) -> list[dict[str, Any]]:
        devices: list[dict[str, Any]] = []
        win32_seen: set[int] = set()
        gamepad_seen: set[int] = set()
        linux_seen: set[str] = set()

        supported, _ = is_controller_supported(controller)
        if not supported:
            return devices

        match controller.type:
            case "Adb":
                for device in Toolkit.find_adb_devices():
                    data = {
                        "name": device.name,
                        "type": "Adb",
                        "adb_path": device.adb_path,
                        "address": device.address,
                        "screencap_methods": str(device.screencap_methods),
                        "input_methods": str(device.input_methods),
                        "config": device.config,
                    }
                    if data not in devices:
                        devices.append(data)
            case "IOS":
                devices.extend(self._find_ios_devices(controller))
            case "Win32":
                assert controller.win32 is not None
                methods = controller_method_ints(controller)
                for device in Toolkit.find_desktop_windows():
                    class_name = device.class_name
                    window_name = device.window_name
                    class_match = not controller.win32.class_regex or re.search(
                        controller.win32.class_regex, class_name
                    )
                    window_match = not controller.win32.window_regex or re.search(
                        controller.win32.window_regex, window_name
                    )
                    if not (class_match and window_match):
                        continue

                    hwnd = int(device.hwnd)
                    if hwnd in win32_seen:
                        continue
                    win32_seen.add(hwnd)

                    devices.append(
                        {
                            "type": "Win32",
                            "hWnd": hwnd,
                            "class_name": class_name,
                            "window_name": window_name,
                            "screencap_methods": methods.get("screencap") or 1,
                            "input_methods": methods.get("mouse")
                            or methods.get("keyboard")
                            or 1,
                        }
                    )
            case "PlayCover":
                return devices
            case "MacOS":
                if not self._ensure_macos_permissions():
                    return devices
                title_regex = controller.macos.title_regex if controller.macos else None
                macos_seen: set[int] = set()
                for device in Toolkit.find_desktop_windows():
                    window_name = device.window_name
                    if title_regex and not re.search(title_regex, window_name):
                        continue
                    window_id = int(device.hwnd or 0)
                    if window_id <= 0 or window_id in macos_seen:
                        continue
                    macos_seen.add(window_id)
                    devices.append(
                        {
                            "type": "MacOS",
                            "hWnd": window_id,
                            # macOS 下 class_name 是所属应用的 bundle id
                            "class_name": device.class_name,
                            "window_name": window_name,
                            "screencap_methods": 0,
                            "input_methods": 0,
                        }
                    )
            case "Linux":
                linux_config = controller.linux
                screencap = (linux_config.screencap if linux_config else None) or "Wlr"
                input_method = (linux_config.input if linux_config else None) or "Wlr"
                pipewire_source = (
                    linux_config.pipewire_source if linux_config else None
                ) or "Gamescope"
                if screencap != "PipeWire" or input_method == "Wlr":
                    for device in Toolkit.find_desktop_windows():
                        socket_path = device.class_name.strip()
                        if not socket_path or socket_path in linux_seen:
                            continue
                        linux_seen.add(socket_path)
                        devices.append(
                            {
                                "type": "Linux",
                                "name": device.window_name,
                                "address": socket_path,
                            }
                        )
                    configured = (
                        (linux_config.wlr_socket_path or "").strip()
                        if linux_config
                        else ""
                    )
                    if configured and configured not in linux_seen:
                        linux_seen.add(configured)
                        devices.append({"type": "Linux", "address": configured})
                if screencap == "PipeWire" and pipewire_source == "Gamescope":
                    for instance in Toolkit.find_gamescope_instances():
                        if instance.pipewire_node_id == 0:
                            continue
                        address = f"gamescope-{instance.display_no}"
                        if address in linux_seen:
                            continue
                        linux_seen.add(address)
                        devices.append(
                            {
                                "type": "Linux",
                                "name": f"Gamescope (display {instance.display_no})",
                                "address": address,
                            }
                        )
                if (
                    screencap == "PipeWire"
                    and pipewire_source == "Portal"
                    and input_method == "UInput"
                ):
                    devices.append(
                        {
                            "type": "Linux",
                            "name": "xdg-desktop-portal",
                            "address": _LINUX_PORTAL_ADDRESS,
                        }
                    )
            case "Gamepad":
                assert controller.gamepad is not None
                methods = controller_method_ints(controller)
                for device in Toolkit.find_desktop_windows():
                    class_name = device.class_name
                    window_name = device.window_name
                    class_match = not controller.gamepad.class_regex or re.search(
                        controller.gamepad.class_regex, class_name
                    )
                    window_match = not controller.gamepad.window_regex or re.search(
                        controller.gamepad.window_regex, window_name
                    )
                    if not (class_match and window_match):
                        continue

                    hwnd = int(device.hwnd)
                    if hwnd in gamepad_seen:
                        continue
                    gamepad_seen.add(hwnd)

                    devices.append(
                        {
                            "type": "Gamepad",
                            "hWnd": hwnd,
                            "class_name": class_name,
                            "window_name": window_name,
                            "screencap_methods": methods.get("screencap") or 1,
                            "gamepad_type": methods.get("gamepad_type") or 0,
                        }
                    )
        return devices

    def _find_ios_devices(self, controller) -> list[dict[str, Any]]:
        ios_config = controller.ios
        connection = (ios_config.connection if ios_config else None) or "Auto"
        try:
            found = Toolkit.find_ios_devices(
                config=(ios_config.config if ios_config else None) or {},
                connection_method=IOS_CONNECTION_METHOD_INTS[connection],
            )
        except RuntimeError as e:
            # xdb Server 未运行等情况：记录原因，仍允许手动填写 UDID
            self.worker.events.send_log(f"iOS 设备扫描失败: {e}")
            return []
        udid = ios_config.udid if ios_config else None
        return [
            {
                "type": "IOS",
                "name": device.name,
                "address": device.udid,
                "screencap_methods": device.screencap_methods,
                "state": device.state,
            }
            for device in found
            if device.udid and (not udid or device.udid == udid)
        ]

    def get_device(self, controller_name: str | None = None) -> dict[str, Any]:
        capabilities = self.build_device_capabilities()
        all_names = [item["name"] for item in capabilities]
        enabled_names = [item["name"] for item in capabilities if item["enabled"]]

        selected_name = controller_name if controller_name in all_names else None
        if not selected_name:
            if enabled_names:
                selected_name = enabled_names[0]
            elif all_names:
                selected_name = all_names[0]

        selected_capability = next(
            (item for item in capabilities if item["name"] == selected_name), None
        )
        devices: list[dict[str, Any]] = []
        if (
            selected_name
            and selected_capability
            and selected_capability["enabled"]
            and selected_capability["search_mode"] == "select"
        ):
            controller = self.get_controller_definition(selected_name)
            if controller is not None:
                devices = self._find_devices_for_controller(controller)

        if selected_name:
            devices = self._merge_custom_devices(selected_name, devices)

        return {
            "controllers": capabilities,
            "selected_controller": selected_name,
            "devices": devices,
        }

    def is_connection_alive(self) -> bool:
        controller = self.worker.device_state.controller
        if not self.worker.device_state.connected or controller is None:
            return False
        return bool(getattr(controller, "connected", False))

    def reset_connection_state(self, reason: str | None = None):
        state = self.worker.device_state
        state_changed = (
            state.connected
            or state.configuration_locked
            or state.controller is not None
            or state.controller_name is not None
            or state.controller_type is not None
        )

        # 销毁 controller sink
        if state.controller is not None:
            self.worker.sinks.unregister_controller_sink(state.controller)

        state.connected = False
        state.configuration_locked = False
        state.controller = None
        state.controller_name = None
        state.controller_type = None
        state.current_resource_name = None

        if reason:
            state.last_device_error = reason
            if state_changed:
                self.worker.events.send_log(reason)

    @staticmethod
    def build_device_model_from_config(
        controller_name: str, device_type: str, device_address: str
    ) -> DeviceModel:
        """从简化设备配置构造 DeviceModel。

        由调度器使用，在执行定时任务前根据存储的设备配置构造 DeviceModel，
        然后传递给 connect() 进行实际连接。

        Args:
            controller_name: 控制器名称（来自 interface.json 的 controller name）
            device_type: 设备类型 ("Adb", "IOS", "Win32", "Gamepad", "MacOS", "PlayCover", "Linux")
            device_address: 设备地址（格式因类型而异）
                - Adb: IP:PORT 地址，如 "127.0.0.1:5555"
                - IOS: 设备 UDID
                - Win32: hWnd 的字符串形式，如 "123456"
                - Gamepad: "hWnd|gamepad_type" 格式，如 "123456|1"
                - MacOS: CGWindowID 的字符串形式，如 "1234"
                - PlayCover: IP:PORT 地址，如 "127.0.0.1:1717"
                - Linux: Wayland socket 路径、gamescope 标识或 "portal"

        Returns:
            构造好的 DeviceModel 实例

        Raises:
            ValueError: 不支持的设备类型
        """
        if device_type == "Adb":
            return DeviceModel(
                type="Adb",
                controller_name=controller_name,
                name=device_address,
                address=device_address,
                adb_path="",
                screencap_methods=0,
                input_methods=0,
                config={},
            )
        if device_type in ("Win32", "MacOS"):
            return DeviceModel(
                type=device_type,
                controller_name=controller_name,
                name=device_address,
                hWnd=int(device_address),
                screencap_methods=0,
                input_methods=0,
            )
        if device_type == "Gamepad":
            hwnd_s, type_s = device_address.split("|", 1)
            return DeviceModel(
                type="Gamepad",
                controller_name=controller_name,
                name=device_address,
                hWnd=int(hwnd_s),
                gamepad_type=int(type_s),
                screencap_methods=0,
            )
        if device_type == "PlayCover":
            return DeviceModel(
                type="PlayCover",
                controller_name=controller_name,
                name=device_address,
                address=device_address,
                uuid="",
            )
        if device_type in ("IOS", "Linux"):
            return DeviceModel(
                type=device_type,
                controller_name=controller_name,
                name=device_address,
                address=device_address,
            )
        raise ValueError(f"不支持的设备类型: {device_type}")

    def _apply_screenshot_target(self, controller, definition) -> None:
        if definition.display_raw:
            controller.set_screenshot_use_raw_size(True)
        elif definition.display_expand:
            controller.set_screenshot_target_expand(*definition.display_expand)
        elif definition.display_long_side:
            controller.set_screenshot_target_long_side(definition.display_long_side)
        else:
            controller.set_screenshot_target_short_side(
                definition.display_short_side or 720
            )

    def connect(self, device_config: DeviceModel) -> bool:
        with self._connect_lock:
            return self._connect(device_config)

    def _connect(self, device_config: DeviceModel) -> bool:
        state = self.worker.device_state
        if state.configuration_locked:
            if not self.is_connection_alive():
                self.reset_connection_state(
                    "检测到设备连接已断开，已解除设备与资源锁定"
                )
            else:
                state.last_device_error = (
                    "设备与资源已锁定，当前生命周期内不允许重新连接"
                )
                self.worker.events.send_log(state.last_device_error)
                return False

        state.last_device_error = None
        device_type = device_config.type
        selected_controller = self.get_controller_definition(
            device_config.controller_name
        )
        if selected_controller is None or selected_controller.type != device_type:
            state.last_device_error = "未找到匹配的控制器配置"
            self.worker.events.send_log(state.last_device_error)
            return False

        supported, reason = is_controller_supported(selected_controller)
        if not supported:
            state.last_device_error = _UNSUPPORTED_REASON_TEXT[reason]
            self.worker.events.send_log(state.last_device_error)
            return False

        if selected_controller.permission_required and not _is_elevated():
            label = (
                self.worker.text.resolve(selected_controller.label)
                or selected_controller.name
            )
            state.last_device_error = (
                f"控制器 {label} 需要管理员权限，请以管理员身份重新启动 MWU"
            )
            self.worker.events.send_log(state.last_device_error)
            return False

        controller = None
        match device_type:
            case "Adb":
                controller = AdbController(
                    adb_path=device_config.adb_path,
                    address=device_config.address,
                    screencap_methods=int(device_config.screencap_methods or 0),
                    input_methods=int(device_config.input_methods or 0),
                    config=device_config.config or {},
                )
            case "IOS":
                controller = self._create_ios_controller(
                    selected_controller, device_config
                )
            case "Win32":
                # 鼠标与键盘方式分别取自控制器定义（AnchoredTouch 仅支持鼠标），
                # 未配置时沿用 MaaFramework 默认的 Seize。
                methods = controller_method_ints(selected_controller)
                controller = Win32Controller(
                    hWnd=device_config.hWnd,
                    screencap_method=int(device_config.screencap_methods or 0)
                    or methods["screencap"]
                    or 1,
                    mouse_method=methods["mouse"] or INPUT_METHOD_INTS["Seize"],
                    keyboard_method=methods["keyboard"] or INPUT_METHOD_INTS["Seize"],
                )
            case "Gamepad":
                controller = GamepadController(
                    hWnd=device_config.hWnd,
                    gamepad_type=int(device_config.gamepad_type or 0),
                    screencap_method=int(device_config.screencap_methods or 0),
                )
            case "PlayCover":
                controller = PlayCoverController(
                    address=device_config.address or "127.0.0.1:1717",
                    uuid=device_config.uuid,
                )
            case "MacOS":
                if not self._ensure_macos_permissions():
                    return False
                controller = self._create_macos_controller(
                    selected_controller, device_config
                )
            case "Linux":
                controller = self._create_linux_controller(
                    selected_controller, device_config
                )
                if controller is None:
                    return False

        self._apply_screenshot_target(controller, selected_controller)
        status = controller.post_connection().wait().succeeded

        conn_fail_msg = "设备连接失败，请检查终端日志"
        if not status:
            state.last_device_error = conn_fail_msg
            self.worker.events.send_log(state.last_device_error)
            return False

        time.sleep(1)
        if self.worker.tasker.bind(self.worker.resource, controller):
            state.connected = True
            state.controller = controller
            state.controller_type = device_type
            state.controller_name = selected_controller.name
            state.last_device_error = None

            # 注册 controller sink
            self.worker.sinks.register_controller_sink(controller)

            self.worker.events.send_log("设备连接成功")
            return True

        state.last_device_error = conn_fail_msg
        self.worker.events.send_log(state.last_device_error)
        return False

    @staticmethod
    def _create_ios_controller(
        selected_controller, device_config: DeviceModel
    ) -> IOSController:
        ios_config = selected_controller.ios
        screencap = ios_screencap_methods(ios_config.screencap if ios_config else None)
        connection = (ios_config.connection if ios_config else None) or "Auto"
        return IOSController(
            udid=device_config.address,
            screencap_methods=MaaIOSScreencapMethodEnum.Default
            if screencap is None
            else screencap,
            connection_method=IOS_CONNECTION_METHOD_INTS[connection],
            config=(ios_config.config if ios_config else None) or {},
        )

    def _find_gamescope_instance(self, address: str):
        """按地址或可用性选择 gamescope 实例。

        显式指定 "gamescope-<display_no>" 时只返回匹配的实例，找不到返回 None，
        避免静默连接到另一个 gamescope 实例；未指定 display 号时返回第一个
        带 PipeWire 节点（pipewire_node_id != 0）的实例；都没有返回 None。
        """
        instances = Toolkit.find_gamescope_instances()
        display_no: int | None = None
        if address.startswith("gamescope-"):
            try:
                display_no = int(address.removeprefix("gamescope-"))
            except ValueError:
                return None
        if display_no is not None:
            for instance in instances:
                if instance.display_no == display_no and instance.pipewire_node_id != 0:
                    return instance
            return None
        for instance in instances:
            if instance.pipewire_node_id != 0:
                return instance
        return None

    def _ensure_macos_permissions(self) -> bool:
        """检查屏幕录制与辅助功能权限；缺失时请求授权、写入 last_device_error 并返回 False。"""
        missing = [
            name
            for permission, name in _MACOS_PERMISSIONS
            if not Toolkit.macos_check_permission(permission)
        ]
        if not missing:
            return True
        for permission, name in _MACOS_PERMISSIONS:
            if name in missing:
                Toolkit.macos_request_permission(permission)
        reason = (
            f"MacOS 控制器缺少{'、'.join(missing)}权限，"
            "请在“系统设置 → 隐私与安全性”中授权运行 MWU 的程序后重启 MWU"
        )
        self.worker.device_state.last_device_error = reason
        self.worker.events.send_log(reason)
        return False

    @staticmethod
    def _create_macos_controller(
        selected_controller, device_config: DeviceModel
    ) -> MacOSController:
        macos_config = selected_controller.macos
        screencap = (macos_config.screencap if macos_config else None) or (
            "ScreenCaptureKit"
        )
        input_method = (macos_config.input if macos_config else None) or "GlobalEvent"
        return MacOSController(
            window_id=device_config.hWnd,
            screencap_method=_MACOS_SCREENCAP_METHODS[screencap],
            input_method=_MACOS_INPUT_METHODS[input_method],
        )

    def _create_linux_controller(
        self, selected_controller, device_config: DeviceModel
    ) -> LinuxController | None:
        """根据控制器 linux 配置与设备地址构造 LinuxController。

        失败时写入 last_device_error 并记录日志，返回 None。
        """

        def fail(reason: str) -> None:
            self.worker.device_state.last_device_error = reason
            self.worker.events.send_log(reason)

        linux_config = selected_controller.linux
        screencap = (
            linux_config.screencap if linux_config and linux_config.screencap else "Wlr"
        )
        input_method = (
            linux_config.input if linux_config and linux_config.input else "Wlr"
        )
        pipewire_source = (
            linux_config.pipewire_source
            if linux_config and linux_config.pipewire_source
            else "Gamescope"
        )
        config: dict[str, Any] = {
            "screencap_method": MaaLinuxScreencapMethodEnum[screencap].value,
            "input_method": MaaLinuxInputMethodEnum[input_method].value,
            "use_win32_vk_code": bool(linux_config and linux_config.use_win32_vk_code),
        }
        gamescope_instance = None
        # 1) PipeWire 截图
        if screencap == "PipeWire" and pipewire_source == "Gamescope":
            gamescope_instance = self._find_gamescope_instance(device_config.address)
            if gamescope_instance is None:
                fail(
                    "未找到可用的 gamescope 实例（需要运行中的 gamescope 且带 PipeWire 截图节点）"
                )
                return None
            config["pw_node_id"] = gamescope_instance.pipewire_node_id
        elif screencap == "PipeWire":  # Portal
            helper = Toolkit.portal_helper_create()
            if not helper.open_stream():
                fail("无法通过 xdg-desktop-portal 打开 PipeWire 流")
                return None
            config["pw_socket_fd"] = helper.get_pipewire_fd()
            config["pw_node_id"] = helper.get_pipewire_node_id()
            del helper  # 与 MaaPiCli 一致：读完 fd/node 即销毁 helper
        # Weston 截图和 Wlr 输入可同时使用同一个 Wayland socket。
        if screencap != "PipeWire" or input_method == "Wlr":
            socket_path = device_config.address
            if (
                socket_path.startswith("gamescope-")
                or socket_path == _LINUX_PORTAL_ADDRESS
            ):
                fail(
                    f"截图方式 {screencap}、输入方式 {input_method} 需要选择 Wayland socket"
                )
                return None
            if screencap == "Weston":
                config["weston_socket_path"] = socket_path
            if screencap in ("Wlr", "ExtImage") or input_method == "Wlr":
                config["wlr_socket_path"] = socket_path
        # 3) 输入方式附加参数
        if input_method == "UInput":
            panel = load_settings_model(self._settings_path()).panel
            if panel.uinputScreenWidth <= 0 or panel.uinputScreenHeight <= 0:
                fail("Linux 控制器 input=UInput 需要屏幕宽高，请在设备选择处填写后重试")
                return None
            config["uinput_screen_width"] = panel.uinputScreenWidth
            config["uinput_screen_height"] = panel.uinputScreenHeight
        if input_method == "Libei":
            if gamescope_instance is not None and gamescope_instance.eis_socket_path:
                config["eis_socket_path"] = gamescope_instance.eis_socket_path
            else:
                fail(
                    "Linux 控制器 input=Libei 需要 gamescope 实例提供 EIS socket，当前组合不支持"
                )
                return None
        return LinuxController(config)

    def set_resource(self, resource_name: str) -> bool:
        state = self.worker.device_state
        if state.configuration_locked:
            if not self.is_connection_alive():
                self.reset_connection_state(
                    "检测到设备连接已断开，已解除设备与资源锁定"
                )
            else:
                state.last_resource_error = (
                    "设备与资源已锁定，当前生命周期内不允许修改资源"
                )
                self.worker.events.send_log(state.last_resource_error)
                return False

        state.last_resource_error = None
        for resource_config in self.worker.interface.resource:
            if resource_config.name != resource_name:
                continue

            if not self.worker.resource.clear():
                state.last_resource_error = "资源清理失败，请稍后重试"
                self.worker.events.send_log(state.last_resource_error)
                return False
            # 资源已清空：加载失败时不能继续报告旧资源名
            state.current_resource_name = None

            controller = self.get_controller_definition(state.controller_name)
            try:
                loaded_paths = [
                    self._load_resource_bundle(path) for path in resource_config.path
                ]
                # hash 只对应 resource.path，必须在加载控制器附加资源之前校验
                if (
                    resource_config.hash
                    and resource_config.hash != self.worker.resource.hash
                ):
                    self.worker.events.send_log(
                        f"资源包校验值不匹配，建议重新下载资源包: {resource_config.name}"
                    )
                attached_paths = self._append_controller_resource_paths(controller)
            except RuntimeError as e:
                state.last_resource_error = str(e)
                self.worker.events.send_log(state.last_resource_error)
                return False

            state.current_resource_name = resource_config.name
            if loaded_paths:
                self.worker.events.send_log(
                    f"资源主路径已加载: {', '.join(loaded_paths)}"
                )
            if attached_paths:
                controller_label = (
                    (controller.label or controller.name) if controller else ""
                )
                self.worker.events.send_log(
                    f"已为控制器 {controller_label} 加载附加资源: {', '.join(attached_paths)}"
                )
            self.worker.events.send_log(f"资源已设置为: {resource_config.name}")
            if state.connected:
                state.configuration_locked = True
            return True

        state.last_resource_error = f"未找到资源: {resource_name}"
        self.worker.events.send_log(state.last_resource_error)
        return False
