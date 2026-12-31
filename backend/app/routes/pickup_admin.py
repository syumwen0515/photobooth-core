"""取件授權的狀態、停用與補發，以及管理員的確認：開放暫停中的取件、第一次升級、重新指定收件政策、被換掉的照片。

- 停用一張：任何帳號，不必再次驗證；子帳號有次數限制。批次停用只有 admin，每次驗證。
- 補發：只有 admin，一次一張。目前可以取件的 10 分鐘內免重複驗證，已停用或暫停中的每次驗證。
- 限時場次：任何帳號都能查看，只有 admin 能改變。收緊期限不必再次驗證；延長還沒過期的，10 分鐘內免重複；
  延長已過期的、移到較寬的期限與整場停用，每次驗證。需要哪一種由 pickup_sessions 依當下的資料決定。
- 其他確認都會讓取件變成可以使用，所以只有 admin 能做，每次都要密碼與新的驗證碼。
"""

import asyncio
import logging
from typing import Any, Callable, Dict, Iterable, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import (
    app_state, auth, config, errors, intake_gate, pickup_access, pickup_codes, pickup_revocation, pickup_sessions, realtime, schemas, site_settings,
    step_up, storage_jobs, watcher, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(f"{config.API_ADMIN_PICKUP_ROUTE}/status", tags=["Pickup"])
async def get_pickup_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 頁面開著就會一直查詢，不能因此延長閒置期限
    web.require_auth(pb_session, touch=False)
    return await asyncio.get_running_loop().run_in_executor(None, pickup_access.status)


def _conflict(exc: pickup_access.ChangedError) -> HTTPException:
    """縮短之後會有照片立刻過期時，畫面要先顯示張數，管理員確認後帶回 X-Pickup-Expiring 再送一次。"""
    headers = {"X-Pickup-Reason": "would-expire", "X-Pickup-Expiring": exc.token} if isinstance(exc, pickup_sessions.WouldExpireError) else None
    return HTTPException(status_code=409, detail=str(exc), headers=headers)


def _check(check: Callable[..., Any], *args: Any) -> None:
    """不能執行時先說明，不用掉驗證碼；真正執行時會再檢查一次。"""
    try:
        check(*args)
    except pickup_access.ChangedError as exc:
        raise _conflict(exc) from exc


async def _confirmed(request: Request, permit: auth.Permit, change: Callable[..., Any], *args: Any,
                     first: Callable[[], None] = lambda: None, then: Callable[[Any], None] = lambda _result: None) -> Any:
    """提交點：登入仍有效、沒有剛開始的備份、還原或重置，才開始寫入。開始之後，請求取消或登出都會做完。

    first 在提交點執行，拋出例外時不寫入；then 在寫入完成後於事件迴圈執行，還原與重置仍然要等它。
    """
    async def commit() -> Any:
        async with intake_gate.working():
            async with web.sensitive_change(permit):
                storage_jobs.refuse_started_job(request)
                first()
                writing = asyncio.get_running_loop().run_in_executor(None, change, *args)
            result = await writing
            then(result)
            # 確定執行了才停止備份：沒有執行（409）時不可白白停掉。這裡不刪除照片，備份不會讀到一半不見的檔案
            storage_jobs.stop_confirmed_backup(request)
            return result

    storage_jobs.refuse_started_job(request)
    try:
        result = await asyncio.shield(asyncio.get_running_loop().create_task(commit()))
    except pickup_access.ChangedError as exc:
        raise _conflict(exc) from exc
    except OSError as exc:
        app_state.audit_note(outcome="unconfirmed" if isinstance(exc, pickup_access.NotConfirmedError) else "failed")
        # 舊的取件碼可能已經停用：其他人的畫面也要更新
        await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_PICKUP_CHANGED})
        raise HTTPException(status_code=500, detail=errors.public_error(exc)) from exc
    app_state.audit_note(outcome="completed")
    await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_PICKUP_CHANGED})
    return result


# ── 停用與補發 ──────────────────────────────────────────────

async def _revoke(request: Request, permit: auth.Permit, photos: Iterable[schemas.PickupTarget], hide_gallery: bool) -> Dict[str, Any]:
    targets = {photo.filename: photo.version for photo in photos}
    entry: Optional[pickup_revocation.Entry] = None
    gallery: Dict[str, Any] = {"gallery_hidden": False, "gallery_error": None}

    def reserve() -> None:
        nonlocal entry
        entry = pickup_revocation.reserve(permit.identity, len(pickup_access.check_revoke(targets)))

    def write() -> pickup_access.Revoked:
        revoked = 0
        try:
            result = pickup_access.revoke(targets)
            revoked = result.revoked
            return result
        finally:
            pickup_revocation.settle(entry, revoked)

    def hide(done: pickup_access.Revoked) -> None:
        """停用已經生效，隱藏失敗時不可當成兩件事都完成。原本就已經停用的不改變相簿：之後可能有人決定要公開。"""
        if not hide_gallery:
            return
        try:
            site_settings.hide_from_gallery(name for name in done.names if pickup_access.has_photo(name))
            gallery["gallery_hidden"] = site_settings.load_gallery_hidden().issuperset(targets)
            if not gallery["gallery_hidden"]:
                gallery["gallery_error"] = "有照片先前已經停用取件，這次沒有改變它的公開相簿狀態；仍然公開的請在卡片上隱藏"
        except (OSError, ValueError, RuntimeError) as exc:
            logger.exception("停用取件後，無法從公開相簿隱藏")
            gallery["gallery_error"] = f"取件已停用，但沒有從公開相簿隱藏：{errors.public_error(exc)}"

    try:
        result = await _confirmed(request, permit, write, first=reserve, then=hide)
    except pickup_revocation.RevocationRefused as exc:
        app_state.audit_note(reason=str(exc))
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    app_state.audit_note(count=result.revoked, already=result.already, saved=result.problem is None,
                         gallery_hidden="failed" if gallery["gallery_error"] else gallery["gallery_hidden"])
    if result.problem:
        app_state.audit_note(outcome="not-saved")  # 已經停用，還沒寫進磁碟
        raise HTTPException(status_code=500, detail="；".join(filter(None, (result.problem, gallery["gallery_error"]))))
    return {"revoked": result.revoked, "already": result.already, **gallery}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/revoke", tags=["Pickup"])
async def revoke_pickup(
    body: schemas.PickupRevokeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """停用一張照片的取件；取件碼永久失效，照片不刪除。重複執行的結果相同。"""
    web.require_auth(pb_session)
    app_state.audit_note(filename=body.filename)
    return await _revoke(request, auth.SessionPermit(pb_session), [body], body.hide_gallery)


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/revoke-selected", tags=["Pickup"])
async def revoke_selected_pickups(
    body: schemas.PickupRevokeSelectedRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """停用選取照片的取件，每次再次驗證。任何一張和管理員確認的不同，就一張都不停用。"""
    web.require_super_admin(pb_session, "僅 admin 可批次停用取件")
    targets = {photo.filename: photo.version for photo in body.photos}
    if len(targets) != len(body.photos):  # 版本可能不同，不能只採用其中一個
        raise HTTPException(status_code=400, detail="同一張照片重複出現，沒有停用任何取件")
    _check(pickup_access.check_revoke, targets)
    permit = await verification.confirm(body.password, body.code)
    return await _revoke(request, permit, body.photos, body.hide_gallery)


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/reissue", tags=["Pickup"])
async def reissue_pickup(
    body: schemas.PickupReissueRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """補發一張照片的取件碼，原本的永久失效；不改變期限（整場停用後的補發要另外指定），也不會重新出現在公開相簿。"""
    web.require_super_admin(pb_session, "僅 admin 可補發取件碼")
    app_state.audit_note(filename=body.filename)
    try:
        plan = pickup_access.check_reissue(body.filename, body.version, body.chosen_terms())
    except pickup_access.ChangedError as exc:
        raise _conflict(exc) from exc
    if plan.done:  # 重新送出的要求：只回傳已經發出的結果，不改變任何資料，也不需要再驗證一次
        app_state.audit_note(repeated=True)
        try:
            done = await asyncio.get_running_loop().run_in_executor(None, pickup_codes.reissued, body.filename, body.version)
        except pickup_access.ChangedError as exc:
            raise _conflict(exc) from exc
        return {"filename": body.filename, **done}
    # 目前不能取件的，補發等於重新開放：和「開放取件」一樣每次驗證，不採用 10 分鐘的範圍
    permit = await verification.confirm(body.password, body.code) if plan.reopening else step_up.ScopePermit(pb_session, step_up.REISSUE)
    issued = await _confirmed(request, permit, pickup_codes.reissue, body.filename, body.version, plan.reopening, body.chosen_terms())
    app_state.audit_executed()
    if pickup_access.photo_state(body.filename) != issued:  # 等待期間其他人又停用或補發：不能把已經失效的碼交給客人
        app_state.audit_note(superseded=True)
        raise HTTPException(status_code=409, detail="已經補發，但取件狀態隨即又被變更。請重新整理，以照片卡片上目前的狀態為準")
    return {"filename": body.filename, **issued}


# ── 管理員的確認 ────────────────────────────────────────────

@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/open", tags=["Pickup"])
async def open_held_pickups(
    body: schemas.PickupOpenRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """開放暫停中的取件；已撤銷、已過期與等待確認的照片不受影響。"""
    web.require_super_admin(pb_session, "僅 admin 可開放暫停中的取件")
    _check(pickup_access.check_open, body.filenames, body.token, body.chosen_terms())
    permit = await verification.confirm(body.password, body.code)
    opened = await _confirmed(request, permit, pickup_access.open_held, body.filenames, body.token, body.chosen_terms())
    app_state.audit_note(count=opened)
    return {"opened": opened}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/upgrade", tags=["Pickup"])
async def confirm_upgrade(
    body: schemas.PickupUpgradeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """沒有授權紀錄的既有照片：確認來源並選擇期限，原本的取件碼照舊使用。"""
    web.require_super_admin(pb_session, "僅 admin 可確認第一次升級")
    _check(pickup_access.check_upgrade, body.token, body.chosen_terms())
    permit = await verification.confirm(body.password, body.code)
    opened = await _confirmed(request, permit, pickup_access.confirm_upgrade, body.token, body.chosen_terms())
    app_state.audit_note(count=opened)
    return {"opened": opened}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/intake", tags=["Pickup"])
async def set_intake_policy(
    body: schemas.PickupIntakeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """把收件方式改為不限期限；只影響之後收到的照片。"""
    web.require_super_admin(pb_session, "僅 admin 可重新指定收件政策")
    app_state.audit_note(policy=body.policy)
    _check(pickup_access.check_intake, body.version)
    permit = await verification.confirm(body.password, body.code)
    await _confirmed(request, permit, pickup_access.set_unlimited_intake, body.version)
    return {"policy": body.policy}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/replacement", tags=["Pickup"])
async def confirm_replacement(
    body: schemas.PickupReplacementRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """檔案被外部程式換掉的照片：確認是原照片的修正版（沿用取件碼），或另一張照片（原取件碼失效，建立新的）。"""
    web.require_super_admin(pb_session, "僅 admin 可確認被換掉的照片")
    _check(pickup_access.check_changed, body.filename, body.revision)
    app_state.audit_note(filename=body.filename, kind="原照片的修正版" if body.same else "另一張照片")
    permit = await verification.confirm(body.password, body.code)
    change = pickup_access.keep_changed_photo if body.same else pickup_codes.replace_changed
    await _confirmed(request, permit, change, body.filename, body.revision)
    return {"filename": body.filename, "same": body.same, "pickup": pickup_access.photo_state(body.filename)["pickup"]}


# ── 限時場次 ────────────────────────────────────────────────

async def _planned(request: Request, token: Optional[str], verification: step_up.Confirmation, body: schemas.PickupStepUpFields,
                   plan: Callable[..., pickup_sessions.Plan], change: Callable[..., Any], *args: Any) -> Any:
    """依當下的資料決定再次驗證，再執行；執行時若需要更嚴格的驗證就不執行（409）。沒有收到回應而重送的要求回傳 None。"""
    try:
        needed = await asyncio.get_running_loop().run_in_executor(None, plan, *args)
    except pickup_access.ChangedError as exc:
        raise _conflict(exc) from exc
    if needed.check == pickup_sessions.EVERY_TIME:
        if not body.password:  # 畫面不一定事先知道需要，收到之後再詢問
            raise step_up.StepUpRequired()
        permit = await verification.confirm(body.password, body.code)
    elif needed.check == pickup_sessions.WITHIN_SCOPE:
        permit = step_up.ScopePermit(token, step_up.EXTEND)
    else:
        permit = auth.SessionPermit(token)
    result = await _confirmed(request, permit, change, *args, needed.check)
    app_state.audit_executed()
    if needed.done:
        app_state.audit_note(repeated=True)
    return result


@router.get(f"{config.API_ADMIN_PICKUP_ROUTE}/sessions", tags=["Pickup"])
async def list_pickup_sessions(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    """場次、張數與目前的收件方式。receiving 只包含已經到達主機、還在處理的檔案；相機、FTP 與後製軟體裡的無從得知。"""
    web.require_auth(pb_session, touch=False)
    overview = await asyncio.get_running_loop().run_in_executor(None, pickup_sessions.overview)
    # 後台上傳的照片已經有授權，檔案監看還在等它穩定時不必再算一次
    return {**overview, "receiving": sum(1 for name in watcher.receiving() if not pickup_access.has_photo(name))}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/sessions", tags=["Pickup"])
async def create_pickup_session(
    body: schemas.PickupSessionCreateRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """建立限時場次並開始收件；原本的場次停止收件，已經收到的照片期限不變。"""
    web.require_super_admin(pb_session, "僅 admin 可建立限時場次")
    name = " ".join(body.name.split())
    if not name or not name.isprintable():
        raise HTTPException(status_code=400, detail="場次名稱不正確")
    app_state.audit_note(session=name, ends_at=body.ends_at, grace_hours=body.grace_hours)
    await _planned(request, pb_session, verification, body, pickup_sessions.plan_create, pickup_sessions.create,
                   name, body.ends_at, body.grace_hours * 3600, body.request_id, body.intake)
    return {"name": name}


def _note_session(session_id: str) -> None:
    session = pickup_sessions.describe(session_id)
    if session:
        app_state.audit_note(session=session["name"], before=session["until"])


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/sessions/change", tags=["Pickup"])
async def change_pickup_session(
    body: schemas.PickupSessionChangeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """結束、縮短或延長一個場次。延長已過期的場次會讓照片恢復取件。"""
    web.require_super_admin(pb_session, "僅 admin 可改變場次期限")
    _note_session(body.session_id)
    app_state.audit_note(ends_at=body.ends_at, grace_hours=body.grace_hours)
    changed = await _planned(request, pb_session, verification, body, pickup_sessions.plan_change, pickup_sessions.change,
                             body.session_id, body.version, body.ends_at, body.grace_hours * 3600, body.confirm_expire)
    app_state.audit_note(count=changed)
    return {"changed": changed}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/sessions/revoke", tags=["Pickup"])
async def revoke_pickup_session(
    body: schemas.PickupSessionRevokeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """整場永久停用取件，不能復原也不能延長。照片、公開相簿與對外通道不變。"""
    web.require_super_admin(pb_session, "僅 admin 可停用整場取件")
    _note_session(body.session_id)
    _check(pickup_sessions.plan_revoke, body.session_id, body.version)
    permit = await verification.confirm(body.password, body.code)
    revoked = await _confirmed(request, permit, pickup_sessions.revoke, body.session_id, body.version)
    app_state.audit_note(count=revoked)
    return {"revoked": revoked}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/move", tags=["Pickup"])
async def move_photos_to_session(
    body: schemas.PickupMoveRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """修正照片的場次歸屬，跟隨新場次的期限。任何一張和畫面上不同，就一張都不移動。"""
    web.require_super_admin(pb_session, "僅 admin 可移動照片的場次")
    targets = {photo.filename: photo.version for photo in body.photos}
    if len(targets) != len(body.photos):
        raise HTTPException(status_code=400, detail="同一張照片重複出現，沒有移動任何照片")
    app_state.audit_note(policy=body.session_id) if body.session_id == "unlimited" else _note_session(body.session_id)
    moved = await _planned(request, pb_session, verification, body, pickup_sessions.plan_move, pickup_sessions.move,
                           targets, body.session_id, body.version)
    app_state.audit_note(count=moved)
    return {"moved": moved}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/limit", tags=["Pickup"])
async def set_photo_limit(
    body: schemas.PickupLimitRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """指定一張照片自己的取件期限；場次與其他照片不變。"""
    web.require_super_admin(pb_session, "僅 admin 可改變取件期限")
    app_state.audit_note(filename=body.filename, before=pickup_access.photo_state(body.filename)["pickup_until"], until=body.until)
    await _planned(request, pb_session, verification, body, pickup_sessions.plan_limit, pickup_sessions.limit,
                   body.filename, body.version, body.until)
    return {"filename": body.filename, "until": body.until}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/clock", tags=["Pickup"])
async def confirm_host_clock(
    body: schemas.PickupClockRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """確認目前的主機時間正確；不會恢復已過期的照片。"""
    web.require_super_admin(pb_session, "僅 admin 可確認主機時間")
    app_state.audit_note(problem=body.problem)
    _check(pickup_sessions.check_clock, body.problem, body.expiring, body.offset)
    permit = await verification.confirm(body.password, body.code)
    expired = await _confirmed(request, permit, pickup_sessions.confirm_clock, body.problem, body.expiring, body.offset)
    app_state.audit_note(count=expired)
    return {"expired": expired}
