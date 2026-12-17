"""Provider account lifecycle and secure persistence; background work never accesses bpy."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from typing import ClassVar

import bpy
from bpy.props import BoolProperty, StringProperty

from ..errors import BlenderTerrainError
from ..io.credential_store import CredentialStoreError, available
from ..providers.portugal import account
from ..providers.portugal.auth import REGISTRATION_URL, CddSession

_generation = 0
_busy = False
_status = ""
_remembered = False
_error = False


@dataclass(slots=True)
class _AccountResult:
    generation: int
    session: CddSession | None = None
    status: str = ""
    error: bool = False
    remembered: bool | None = None


_results: SimpleQueue[_AccountResult] = SimpleQueue()
_result_lock = Lock()
_vault_lock = Lock()


def _publish(result: _AccountResult) -> None:
    with _result_lock:
        if result.generation != _generation:
            if result.session is not None:
                result.session.close()
        else:
            _results.put(result)


def _connect(session: CddSession, generation: int, remember: bool) -> None:
    try:
        session.login()
    except BlenderTerrainError as exc:
        session.close()
        _publish(_AccountResult(generation, status=str(exc), error=True))
        return
    except Exception:
        session.close()
        _publish(_AccountResult(generation, status="Cannot connect to DGT CDD; retry", error=True))
        return
    result = _AccountResult(generation, session)
    if remember:
        with _vault_lock:
            if generation != _generation:
                session.close()
                return
            try:
                account.remember_account(session)
                result.remembered = True
            except CredentialStoreError as exc:
                result.error = True
                result.status = f"Connected for this session; account was not saved. {exc}"
    _publish(result)


def _restore(generation: int) -> None:
    try:
        with _vault_lock:
            session = account.restore_account() if generation == _generation else None
        _publish(_AccountResult(
            generation, session,
            remembered=session is not None,
        ))
    except CredentialStoreError as exc:
        _publish(_AccountResult(generation, status=str(exc), error=True))


def _forget(generation: int) -> None:
    try:
        # Serialize vault operations so forgetting also removes an earlier save
        # that was already running when the user requested removal.
        with _vault_lock:
            if generation != _generation:
                return
            account.forget_account()
        _publish(_AccountResult(generation, remembered=False))
    except CredentialStoreError as exc:
        _publish(_AccountResult(generation, status=str(exc), error=True))


def _start(status: str) -> int:
    global _generation, _busy, _status, _error
    with _result_lock:
        _generation += 1
    _busy, _status, _error = True, status, False
    if not bpy.app.timers.is_registered(_poll_connection):
        bpy.app.timers.register(_poll_connection, first_interval=0.2, persistent=True)
    return _generation


def schedule_restore() -> None:
    """Restore locally after registration, without network or scene changes."""
    if available() and not bpy.app.timers.is_registered(_restore_on_timer):
        bpy.app.timers.register(_restore_on_timer, first_interval=0.1, persistent=True)


def _restore_on_timer() -> None:
    if _busy or account.current_session() is not None:
        return
    generation = _start("Restoring saved account")
    Thread(target=_restore, args=(generation,), daemon=True).start()


def _poll_connection() -> float | None:
    global _busy, _status, _remembered, _error
    try:
        result = _results.get_nowait()
    except Empty:
        return 0.2 if _busy else None
    if result.generation != _generation:
        if result.session is not None:
            result.session.close()
        return 0.2 if _busy else None
    _busy, _status, _error = False, result.status, result.error
    if result.remembered is not None:
        _remembered = result.remembered
    account.use_session(result.session)
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "PREFERENCES"}:
                area.tag_redraw()
    return None


def shutdown() -> None:
    """Clear only RAM on disconnect/unregister; remembered accounts survive."""
    global _generation, _busy, _status, _error
    with _result_lock:
        _generation += 1
        while not _results.empty():
            result = _results.get_nowait()
            if result.session is not None:
                result.session.close()
    _busy, _error = False, False
    _status = ""
    account.use_session(None)
    for callback in (_poll_connection, _restore_on_timer):
        if bpy.app.timers.is_registered(callback):
            bpy.app.timers.unregister(callback)


def draw_provider_account_status(layout: bpy.types.UILayout, provider_id: str) -> None:
    """Show account readiness beside a product; editing belongs in preferences."""
    if provider_id != "dgt_cdd":
        return
    current = account.current_session()
    if _busy:
        text, icon = f"DGT CDD: {_status}", "TIME"
    elif _error:
        text, icon = "DGT CDD: Review account in preferences", "ERROR"
    elif current is None:
        text, icon = "DGT CDD: Sign in via add-on preferences", "LOCKED"
    elif current.connected:
        text, icon = "DGT CDD: Authenticated", "CHECKMARK"
    else:
        text, icon = "DGT CDD: Account configured", "USER"
    row = layout.row()
    row.alert = _error
    row.label(text=text, icon=icon)


def draw_provider_account(layout: bpy.types.UILayout, provider_id: str) -> None:
    """Draw account configuration exclusively in add-on preferences."""
    if provider_id != "dgt_cdd":
        return
    box = layout.box()
    box.label(text="Portugal · DGT CDD", icon="LOCKED")
    box.label(text="Enables DTM and DSM downloads for mainland Portugal and the Azores")
    current = account.current_session()
    if current is not None:
        box.label(text=current.worker_credentials()['email'], icon="USER")
    if _error:
        status = box.column(align=True)
        status.alert = True
        for line in textwrap.wrap(_status, width=48):
            status.label(text=line, icon="ERROR")
    controls = box.row(align=True)
    connect = controls.row(align=True)
    connect.enabled = not _busy
    if _busy:
        connect_text, connect_icon = _status, "TIME"
    elif current is not None:
        connect_text = (
            "Connected · Change Account" if current.connected else "Saved Account · Change"
        )
        connect_icon = "CHECKMARK" if current.connected else "USER"
    else:
        connect_text, connect_icon = "Connect Account", "USER"
    connect.operator("blender_terrain.connect_dgt", text=connect_text, icon=connect_icon)
    if _busy or current is not None:
        disconnect = controls.row(align=True)
        disconnect.operator("blender_terrain.disconnect_dgt",
                            text="Cancel" if _busy else "Disconnect")
    if available() and (_remembered or _error):
        box.operator("blender_terrain.forget_dgt", text="Forget Saved Account", icon="TRASH")
    link = box.operator("wm.url_open", text="DGT registration / account portal", icon="URL")
    link.url = REGISTRATION_URL


class BLENDERTERRAIN_OT_connect_dgt(bpy.types.Operator):
    bl_idname = "blender_terrain.connect_dgt"
    bl_label = "Connect DGT CDD account"
    bl_description = "Connect a free DGT account and remember it securely on this computer"
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    email: StringProperty(name="DGT account email", options={"SKIP_SAVE"}, maxlen=320)
    password: StringProperty(name="Password", subtype="PASSWORD", options={"SKIP_SAVE"}, maxlen=512)
    remember_account: BoolProperty(
        name="Remember account on this computer", default=True, options={"SKIP_SAVE"},
        description="Store the account in the operating system password manager",
    )

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        self.password = ""
        current = account.current_session()
        if current is not None:
            self.email = current.worker_credentials()['email']
        self.remember_account = available()
        return context.window_manager.invoke_props_dialog(self, width=440)

    def draw(self, context: bpy.types.Context) -> None:
        self.layout.prop(self, "email")
        self.layout.prop(self, "password")
        row = self.layout.row()
        row.enabled = available()
        row.prop(self, "remember_account")
        if not available():
            self.layout.label(text="Secure storage unavailable; this connection is session-only")
        else:
            self.layout.label(text="Passwords are kept in the system password manager")

    def execute(self, context: bpy.types.Context) -> set[str]:
        if not bpy.app.online_access:
            self.password = ""
            self.report({"ERROR"}, "Enable Allow Online Access in Blender preferences")
            return {"CANCELLED"}
        current = account.current_session()
        password = self.password
        if (not password and current is not None
                and current.worker_credentials()['email'] == self.email.strip()):
            password = current.worker_credentials()['password']
        if _busy or not self.email.strip() or not password:
            self.password = ""
            self.report({"ERROR"}, "Enter the DGT account email and password")
            return {"CANCELLED"}
        session = CddSession(self.email, password)
        self.password = ""
        account.use_session(None)
        generation = _start("Connecting")
        Thread(target=_connect, args=(session, generation, self.remember_account and available()),
               daemon=True).start()
        return {"FINISHED"}

    def cancel(self, context: bpy.types.Context) -> None:
        self.password = ""


class BLENDERTERRAIN_OT_disconnect_dgt(bpy.types.Operator):
    bl_idname = "blender_terrain.disconnect_dgt"
    bl_label = "Disconnect DGT account"
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def execute(self, context: bpy.types.Context) -> set[str]:
        shutdown()
        return {"FINISHED"}


class BLENDERTERRAIN_OT_forget_dgt(bpy.types.Operator):
    bl_idname = "blender_terrain.forget_dgt"
    bl_label = "Forget saved DGT account"
    bl_description = "Remove the remembered DGT account from the system password manager"
    bl_options: ClassVar[set[str]] = {"INTERNAL"}

    def execute(self, context: bpy.types.Context) -> set[str]:
        account.use_session(None)
        generation = _start("Removing saved account")
        Thread(target=_forget, args=(generation,), daemon=True).start()
        return {"FINISHED"}
