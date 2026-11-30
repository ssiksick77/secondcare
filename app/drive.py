"""Google Drive 연동 (OAuth, drive.file 범위).

- 자격증명: 로그인과 같은 OAuth 클라이언트 (auth.client_path(): LEDGER_OAUTH_CLIENT, 기본 app/google_client_secret.json)
- 토큰: app/google_token.json (설정의 '드라이브 연결'로 사용자 브라우저에서 동의한 뒤 저장, 자동 갱신)
- 루트: 내 드라이브/SecondCare (앱이 생성). 아래는 장부 연도별 (2026-11-30 사용자 결정):
    SecondCare/YYYY/연구비/과제코드/거래번호, SecondCare/YYYY/적립금/거래처코드/적립번호, SecondCare/YYYY/기타증빙/신청/신청번호
- 계정 이전 (drive_move.py): 새 계정 토큰을 받아 두고(google_token_new.json), 옛 계정에서 내려받아 새 계정에 다시 올린다.
  drive.file 범위는 앱이 그 계정으로 만든 파일만 보므로 공유·소유권 이전으로는 옮길 수 없다. 옛 파일은 지우지 않는다.
- LEDGER_DRIVE_MOCK=1 이면 드라이브 대신 app/drive_mock/ 로컬 폴더에 저장 (테스트·오프라인용).
  LEDGER_DRIVE_MOCK_DIR 로 그 폴더를 바꿀 수 있다 (상대 경로는 app 폴더 기준).
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import shutil
import threading
from pathlib import Path

import auth

APP_DIR = Path(__file__).resolve().parent
TOKEN_PATH = APP_DIR / "google_token.json"
FOLDER_CACHE = APP_DIR / "drive_folders.json"
_MOCK_ENV = os.environ.get("LEDGER_DRIVE_MOCK_DIR", "").strip()
MOCK_DIR = (APP_DIR / _MOCK_ENV).resolve() if _MOCK_ENV else APP_DIR / "drive_mock"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
ROOT_NAME = "SecondCare"
# 계정 이전: 옛 계정 토큰·폴더 캐시(이전이 끝나도 남긴다), 새 계정 토큰(이전 시작 전), 진행 기록 {state, map: {옛 파일ID: {id, name, folder}}, …}
OLD_TOKEN_PATH = APP_DIR / "google_token_old.json"
NEW_TOKEN_PATH = APP_DIR / "google_token_new.json"
OLD_CACHE = APP_DIR / "drive_folders_old.json"
MOVE_LOG = APP_DIR / "drive_move.json"

_lock = threading.RLock()
_service = None
_old_service = None
_tl = threading.local()  # .mover = True: 이전 작업 스레드 (이전 중 잠금을 지나간다)


class DriveError(Exception):
    pass


def mock() -> bool:
    return os.environ.get("LEDGER_DRIVE_MOCK") == "1"


def configured() -> bool:
    return mock() or auth.client_path().exists()


def connected() -> bool:
    return mock() or (TOKEN_PATH.exists() and not _expired_flag())


EXPIRED_FLAG = APP_DIR / "google_token.expired"


def _expired_flag() -> bool:
    return EXPIRED_FLAG.exists()


def _mark_expired():
    EXPIRED_FLAG.write_text("expired", encoding="utf-8")


def _rm(p: Path):
    """Docker 에서는 이 파일들이 /data 로 가는 심볼릭 링크다: 링크가 아니라 가리키는 파일을 지운다."""
    p.resolve().unlink(missing_ok=True)


def _clear_expired():
    _rm(EXPIRED_FLAG)


def status() -> dict:
    mv = _move_load()
    return {"mock": mock(), "configured": configured(), "connected": connected(), "expired": _expired_flag(),
            "client_secret_path": str(auth.client_path()), "root": ROOT_NAME,
            "move": {k: mv.get(k) for k in ("state", "done", "total", "gone", "errors")} if mv.get("state") else None}


# ---------- 폴더 자리·계정 이전 상태 ----------
def exec_parts(year: str, fund: str, number: str) -> list[str]:
    return [year, "연구비", safe_part(fund), number]


def deposit_parts(year: str, number: str) -> list[str]:
    """적립번호 = {거래처코드}-{적립|사용}-YYYY-NNN: 앞자리가 거래처코드."""
    return [year, "적립금", safe_part(number.split("-")[0]), number]


def request_parts(year: str, number: str) -> list[str]:
    return [year, "기타증빙", "신청", number]


def _move_load() -> dict:
    try:
        return json.loads(MOVE_LOG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _move_save(d: dict):
    MOVE_LOG.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def move_state() -> str:
    return _move_load().get("state") or ""


def moving() -> bool:
    """토큰은 새 계정인데 장부의 파일 ID 는 아직 옛 계정 것인 동안. 이때 드라이브를 물으면 전부 404 라
    증빙 동기화가 장부 행을 지운다: 이전 스레드 밖의 드라이브 호출을 막는다 (_busy)."""
    return move_state() in ("running", "error")


def _busy():
    if not getattr(_tl, "mover", False) and not mock() and moving():
        raise DriveError("드라이브를 다른 계정으로 옮기는 중입니다. 이전이 끝난 뒤 다시 시도하세요 (설정에서 진행 상태 확인).")


def _mv(src: Path, dst: Path):
    """Docker 에서는 둘 다 /data 로 가는 심볼릭 링크라 rename 대신 내용을 옮긴다."""
    dst.write_bytes(src.read_bytes())
    _rm(src)


# ---------- 인증 ----------
def _old_creds():
    """옛 계정 토큰 (이전 중 내려받기용). 만료 표시는 건드리지 않는다."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not OLD_TOKEN_PATH.exists():
        raise DriveError("옛 계정의 토큰이 없습니다.")
    creds = Credentials.from_authorized_user_file(str(OLD_TOKEN_PATH), SCOPES)
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            OLD_TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
        except Exception as e:
            raise DriveError("옛 계정의 드라이브 인증이 만료되었습니다. 이전을 취소하고 옛 계정으로 '다시 연결'한 뒤 다시 시작하세요.") from e
    if not creds.valid:
        raise DriveError("옛 계정의 드라이브 인증이 만료되었습니다. 이전을 취소하고 옛 계정으로 '다시 연결'한 뒤 다시 시작하세요.")
    return creds


def _creds():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not TOKEN_PATH.exists():
        raise DriveError("구글 드라이브가 연결되지 않았습니다. 설정에서 '드라이브 연결'을 누르세요.")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
        except Exception as e:  # refresh token 만료(테스트 모드 7일) 등
            _mark_expired()
            raise DriveError("드라이브 인증이 만료되었습니다 (테스트 모드 앱은 7일마다 만료). 설정에서 '다시 연결'을 누르세요.") from e
    if not creds.valid:
        _mark_expired()
        raise DriveError("드라이브 인증이 만료되었습니다. 설정에서 '다시 연결'을 누르세요.")
    _clear_expired()
    return creds


def _flow(state: str | None = None):
    """로그인과 같은 OAuth 클라이언트·리다이렉트 URI 를 쓴다 (auth.py): 구글 콘솔에 등록된 주소가 그것뿐이고,
    서버(Docker)에는 브라우저가 없어 run_local_server 를 쓸 수 없다 (2026-11-12)."""
    from google_auth_oauthlib.flow import Flow
    try:
        info = auth.client_info()
    except auth.AuthError as e:
        raise DriveError(str(e)) from e
    uri = auth.redirect_uri()
    if uri.startswith("http://"):  # 로컬(루프백)은 http. oauthlib 기본은 https 만 허용
        os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = Flow.from_client_config({"web": info}, scopes=SCOPES, state=state)
    flow.redirect_uri = uri
    return flow


MOVE_STATE_HEAD = "drivemove."


def connect_url(move: bool = False) -> tuple[str, str, str]:
    """(구글 동의 화면 주소, state, PKCE verifier). 사용자의 브라우저가 이 주소로 가고, 구글은 /auth/callback 으로 돌아온다.
    move=True: 다른 계정으로 이전할 새 계정의 동의 (finish_connect 가 토큰을 google_token_new.json 에 따로 둔다)."""
    if move:
        if not connected():
            raise DriveError("지금 계정의 드라이브 연결이 살아 있어야 옮길 수 있습니다. 먼저 '다시 연결'을 누르세요.")
        if moving():
            raise DriveError("이미 이전이 진행 중입니다.")
    flow = _flow()
    # state 의 "drive." / "drivemove." 머리로 /auth/callback 이 로그인 콜백과 구분한다
    url, state = flow.authorization_url(access_type="offline", prompt="select_account consent", include_granted_scopes="false",
                                        state=(MOVE_STATE_HEAD if move else "drive.") + secrets.token_urlsafe(24))
    return url, state, flow.code_verifier


def _not_found(e) -> bool:
    """구글의 404 인가. 오류 글에는 요청 주소(파일 ID)가 들어 있어 '404' 만 찾으면 ID 에 걸린다."""
    return "HttpError 404" in str(e) or "notFound" in str(e)


def _check_same_drive(creds):
    """새 토큰이 기존 '증빙관리' 폴더를 볼 수 있어야 한다. 다른 계정·다른 프로젝트의 토큰이면 기존 파일이 404 가 되고,
    증빙 동기화(store.evidence_sync)가 장부의 증빙 행을 지운다. '연결 해제'(폴더 캐시 삭제) 뒤에는 확인하지 않는다."""
    cache = _cache_load()
    root = cache.get(ROOT_NAME) or cache.get("증빙관리")  # 2026-11-30 이전의 루트 이름
    if not root:
        return
    from googleapiclient.discovery import build
    try:
        build("drive", "v3", credentials=creds, cache_discovery=False).files().get(fileId=root["id"], fields="id").execute()
    except Exception as e:
        if not _not_found(e):  # 네트워크 오류 등: 계정 탓이 아니다
            raise DriveError(f"기존 '증빙관리' 폴더를 확인하지 못했습니다. 다시 시도하세요. ({str(e)[:40]} … {str(e)[-80:]})") from e
        raise DriveError("이 구글 계정으로는 기존 '증빙관리' 폴더를 열 수 없습니다. 처음 연결한 계정으로 다시 시도하세요. "
                         "(다른 계정으로 바꾸면 기존 증빙 파일을 볼 수 없고, 그 증빙 기록은 다음 조회 때 장부에서 지워집니다)") from e


def finish_connect(code: str, state: str, verifier: str | None) -> dict:
    """콜백: 코드를 토큰으로 바꿔 저장한다. state 대조는 호출자(main.py)가 서명 쿠키로 한다."""
    flow = _flow(state=state)
    flow.code_verifier = verifier
    try:
        flow.fetch_token(code=code)
    except Exception as e:
        raise DriveError(f"구글 토큰을 받지 못했습니다. 다시 시도하세요. {str(e)[:120]}") from e
    creds = flow.credentials
    if not creds.refresh_token:  # 없으면 1시간 뒤 다시 만료된다
        raise DriveError("구글이 갱신 토큰을 주지 않았습니다. 다시 시도하세요.")
    if state.startswith(MOVE_STATE_HEAD):
        if not connected() or moving():
            raise DriveError("이전을 시작할 수 없는 상태입니다. 설정에서 드라이브 상태를 확인하세요.")
        try:
            _check_same_drive(creds)
        except DriveError as e:
            if "열 수 없습니다" not in str(e):
                raise
        else:
            if _cache_load().get(ROOT_NAME) or _cache_load().get("증빙관리"):  # 기존 폴더가 보인다 = 같은 계정
                raise DriveError("지금 연결된 계정과 같은 계정입니다. 옮겨 갈 새 계정으로 로그인하세요.")
        NEW_TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
        _move_save({"state": "ready", "map": {}})
        return status()
    _check_same_drive(creds)
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    _clear_expired()
    global _service
    _service = None
    return status()


def move_begin():
    """이전 시작: 지금 토큰·폴더 캐시를 옛 계정 자리로 옮기고 새 계정 토큰을 쓴다. 이때부터 moving()."""
    global _service, _old_service
    with _lock:
        if move_state() != "ready" or not NEW_TOKEN_PATH.exists() or not TOKEN_PATH.exists():
            raise DriveError("이전할 새 계정이 준비되지 않았습니다.")
        _mv(TOKEN_PATH, OLD_TOKEN_PATH)
        if FOLDER_CACHE.exists():
            _mv(FOLDER_CACHE, OLD_CACHE)
        _mv(NEW_TOKEN_PATH, TOKEN_PATH)
        _clear_expired()
        _service = _old_service = None
        _move_save({**_move_load(), "state": "running"})


def move_progress(**kw):
    with _lock:
        _move_save({**_move_load(), **kw})


def move_map() -> dict:
    return _move_load().get("map") or {}


def move_cancel() -> dict:
    """이전 취소: 옛 계정으로 되돌린다. 새 계정에 이미 올린 파일은 그대로 남는다 (장부는 아직 바뀌지 않았다)."""
    global _service, _old_service
    with _lock:
        st = move_state()
        if st in ("running", "error"):
            if _move_load().get("remapped"):
                raise DriveError("일부 연도의 장부가 이미 새 계정의 파일을 가리킵니다. 취소할 수 없으니 '다시 시도'로 나머지를 옮기세요.")
            if not OLD_TOKEN_PATH.exists():
                raise DriveError("옛 계정의 토큰이 없어 되돌릴 수 없습니다.")
            _mv(OLD_TOKEN_PATH, TOKEN_PATH)
            _rm(FOLDER_CACHE)
            if OLD_CACHE.exists():
                _mv(OLD_CACHE, FOLDER_CACHE)
        elif st == "ready":
            _rm(NEW_TOKEN_PATH)
        else:
            raise DriveError("취소할 이전이 없습니다.")
        _rm(MOVE_LOG)
        _service = _old_service = None
    return status()


class mover:
    """with drive.mover(): 이 스레드의 드라이브 호출은 이전 중 잠금을 지나간다."""
    def __enter__(self):
        _tl.mover = True

    def __exit__(self, *a):
        _tl.mover = False


def fetch_old(file_id: str) -> tuple[bytes, str] | None:
    """옛 계정에서 파일을 내려받는다 → (내용, MIME). 없거나 휴지통이면 None."""
    global _old_service
    def run():
        global _old_service
        if _old_service is None:
            from googleapiclient.discovery import build
            _old_service = build("drive", "v3", credentials=_old_creds(), cache_discovery=False)
        try:
            meta = _old_service.files().get(fileId=file_id, fields="mimeType, trashed").execute()
            if meta.get("trashed"):
                return None
            return _old_service.files().get_media(fileId=file_id).execute(), meta.get("mimeType") or ""
        except Exception as e:
            if _not_found(e):
                return None
            raise
    with _lock:
        try:
            return run()
        except DriveError:
            raise
        except Exception as e:
            raise DriveError(f"옛 계정에서 내려받기 실패: {str(e)[:200]}") from e


def disconnect() -> dict:
    global _service
    if move_state():
        raise DriveError("계정 이전이 진행 중입니다. 먼저 이전을 끝내거나 취소하세요.")
    _service = None
    _rm(TOKEN_PATH)
    _rm(FOLDER_CACHE)
    _clear_expired()
    return status()


def save_client_secret(data: bytes):
    try:
        j = json.loads(data.decode("utf-8"))
    except Exception:
        raise DriveError("JSON 파일이 아닙니다.")
    info = j.get("web") or j.get("installed") if isinstance(j, dict) else None
    if not isinstance(info, dict) or not all(info.get(k) for k in ("client_id", "auth_uri", "token_uri")):  # Flow 가 요구하는 항목
        raise DriveError("OAuth 클라이언트 JSON 형식이 아닙니다 ('web' 또는 'installed' 항목에 client_id, auth_uri, token_uri 필요).")
    uri = auth.redirect_uri()
    if not j.get("web") and not uri.startswith(("http://127.0.0.1", "http://localhost")):
        raise DriveError(f"'데스크톱 앱' 유형은 리다이렉트 주소 {uri} 를 받지 않습니다. '웹 애플리케이션' 유형으로 발급하세요.")
    auth.client_path().write_bytes(data)  # 구글 로그인도 이 파일을 쓴다 (_flow)


def _svc():
    global _service
    if _service is None:
        from googleapiclient.discovery import build
        _service = build("drive", "v3", credentials=_creds(), cache_discovery=False)
    return _service


def _guard(thunk):
    try:
        return thunk()
    except DriveError:
        raise
    except Exception as e:  # googleapiclient.errors.HttpError 등
        msg = str(e)
        if "invalid_grant" in msg or "Token has been expired" in msg:
            _mark_expired()
            raise DriveError("드라이브 인증이 만료되었습니다. 설정에서 '다시 연결'을 누르세요.")
        raise DriveError(f"드라이브 오류: {msg[:200]}")


# ---------- 폴더 ----------
def _cache_load() -> dict:
    try:
        return json.loads(FOLDER_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _cache_save(d: dict):
    FOLDER_CACHE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _find_or_create_folder(name: str, parent: str | None) -> str:
    svc = _svc()
    q = f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    q += f" and '{parent}' in parents" if parent else " and 'root' in parents"
    res = svc.files().list(q=q, fields="files(id)", pageSize=5).execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent:
        meta["parents"] = [parent]
    return svc.files().create(body=meta, fields="id").execute()["id"]


def ensure_folder(parts: list[str], root: str | None = None) -> dict:
    """root/parts... 폴더를 보장하고 {id, url} 반환. root 기본값은 증빙 루트(ROOT_NAME)."""
    root = root or ROOT_NAME
    key = "/".join([root] + parts)
    _busy()
    if mock():
        p = MOCK_DIR.joinpath(root, *parts)
        p.mkdir(parents=True, exist_ok=True)
        return {"id": key, "url": p.resolve().as_uri()}
    with _lock:
        cache = _cache_load()
        if key in cache:
            try:  # 폴더가 휴지통/삭제됐으면 캐시를 버리고 다시 만든다
                meta = _guard(lambda: _svc().files().get(fileId=cache[key]["id"], fields="trashed").execute())
                if not meta.get("trashed"):
                    return cache[key]
            except DriveError as e:  # 만료·네트워크 오류로는 캐시를 버리지 않는다: 다시 연결할 때 계정 확인에 쓴다 (_check_same_drive)
                if not _not_found(e):
                    raise
            cache = {k: v for k, v in cache.items() if not k.startswith(key.split("/")[0])}
            _cache_save(cache)
        def run():
            parent = None
            path = []
            for name in [root] + parts:
                path.append(name)
                k = "/".join(path)
                if k in cache:
                    parent = cache[k]["id"]
                    continue
                parent = _find_or_create_folder(name, parent)
                cache[k] = {"id": parent, "url": f"https://drive.google.com/drive/folders/{parent}"}
            _cache_save(cache)
            return cache[key]
        return _guard(run)


# ---------- 파일 ----------
def upload(folder: dict, name: str, data: bytes, mime: str) -> dict:
    """파일 업로드 → {id, url, size}"""
    _busy()
    if mock():
        p = MOCK_DIR.joinpath(*folder["id"].split("/")) / name
        p.write_bytes(data)
        return {"id": f"mock:{p.relative_to(MOCK_DIR).as_posix()}", "url": p.resolve().as_uri(), "size": len(data)}
    from googleapiclient.http import MediaIoBaseUpload
    def run():
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime or "application/octet-stream", resumable=len(data) > 5 * 1024 * 1024)
        f = _svc().files().create(body={"name": name, "parents": [folder["id"]]}, media_body=media,
                                  fields="id, webViewLink, size").execute()
        return {"id": f["id"], "url": f.get("webViewLink", ""), "size": int(f.get("size") or len(data))}
    return _guard(run)


def copy(file_id: str, folder: dict, name: str) -> dict:
    """드라이브 파일을 다른 폴더로 복사 → {id, url, size}. 모의 모드는 파일 복사."""
    if file_id.startswith("mock:"):
        src = MOCK_DIR / file_id[5:]
        dst = MOCK_DIR.joinpath(*folder["id"].split("/")) / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return {"id": f"mock:{dst.relative_to(MOCK_DIR).as_posix()}", "url": dst.resolve().as_uri(), "size": dst.stat().st_size}
    _busy()
    def run():
        f = _svc().files().copy(fileId=file_id, body={"name": name, "parents": [folder["id"]]}, fields="id, webViewLink, size").execute()
        return {"id": f["id"], "url": f.get("webViewLink", ""), "size": int(f.get("size") or 0)}
    return _guard(run)


def trash(file_id: str):
    """드라이브 휴지통으로 이동 (복구 가능)."""
    if not file_id:
        return
    if file_id.startswith("mock:"):
        p = MOCK_DIR / file_id[5:]
        if p.exists():
            t = MOCK_DIR / "_trash"
            t.mkdir(exist_ok=True)
            shutil.move(str(p), str(t / p.name))
        return
    _busy()
    _guard(lambda: _svc().files().update(fileId=file_id, body={"trashed": True}).execute())


def rename(file_id: str, name: str) -> dict:
    """드라이브 파일 이름 변경 → {id, url}. 모의 모드는 파일을 옮기므로 id 가 바뀐다."""
    if file_id.startswith("mock:"):
        p = MOCK_DIR / file_id[5:]
        q = p.with_name(name)
        if p.exists() and p != q:
            p.rename(q)
        return {"id": f"mock:{q.relative_to(MOCK_DIR).as_posix()}", "url": q.resolve().as_uri()}
    _busy()
    _guard(lambda: _svc().files().update(fileId=file_id, body={"name": name}, fields="id").execute())
    return {"id": file_id, "url": file_url(file_id)}


def file_meta(file_id: str) -> dict | None:
    """드라이브의 현재 파일 정보 {name, trashed}. 없으면(삭제·권한 없음) None. 모의 모드는 파일 존재 여부로 판단."""
    if not file_id:
        return None
    if file_id.startswith("mock:"):
        p = MOCK_DIR / file_id[5:]
        return {"name": p.name, "trashed": False} if p.exists() else None
    _busy()
    def run():
        try:
            f = _svc().files().get(fileId=file_id, fields="name, trashed, parents").execute()
        except Exception as e:
            if _not_found(e):
                return None
            raise
        return {"name": f.get("name") or "", "trashed": bool(f.get("trashed")), "parents": list(f.get("parents") or [])}
    return _guard(run)


def fix_folder_name(folder_id: str, expected: str) -> bool:
    """폴더 이름이 expected(현재 번호)와 다르면 바꾸고 캐시 키도 옮긴다 (번호 재부여 뒤 정리). 바꿨으면 True."""
    if not folder_id or folder_id.startswith("mock:") or mock():
        return False
    _busy()
    def run():
        f = _svc().files().get(fileId=folder_id, fields="name").execute()
        if (f.get("name") or "") == expected:
            return False
        _svc().files().update(fileId=folder_id, body={"name": expected}, fields="id").execute()
        with _lock:
            cache = _cache_load()
            for k, v in list(cache.items()):
                if v.get("id") == folder_id:
                    del cache[k]
                    cache["/".join(k.split("/")[:-1] + [expected])] = v
            _cache_save(cache)
        return True
    return _guard(run)


def file_url(file_id: str) -> str:
    if file_id.startswith("mock:"):
        return (MOCK_DIR / file_id[5:]).resolve().as_uri()
    return f"https://drive.google.com/file/d/{file_id}/view"


# ---------- 썸네일 (증빙 표 미리보기) ----------
_IMG_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


def _downscale(data: bytes, mime: str, box: int = 160) -> tuple[bytes, str]:
    """Pillow 가 있으면 작은 JPEG/PNG 로 줄임. 없거나 실패하면 원본 그대로."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.thumbnail((box, box))
        out = io.BytesIO()
        if im.mode in ("RGBA", "LA", "P"):
            im.save(out, "PNG", optimize=True)
            return out.getvalue(), "image/png"
        im.convert("RGB").save(out, "JPEG", quality=80)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


def thumbnail(file_id: str) -> tuple[bytes, str] | None:
    """이미지 증빙의 작은 미리보기 (bytes, mime). 이미지가 아니거나 못 받으면 None."""
    if not file_id:
        return None
    if file_id.startswith("mock:"):
        root = MOCK_DIR.resolve()
        p = (MOCK_DIR / file_id[5:]).resolve()
        if root not in p.parents or not p.is_file():  # 모의 폴더 밖 경로는 거부
            return None
        mime = _IMG_EXT.get(p.suffix.lower())
        if not mime:
            return None
        return _downscale(p.read_bytes(), mime)
    if mock() or not connected() or moving():
        return None

    def meta():
        with _lock:
            return _svc().files().get(fileId=file_id, fields="thumbnailLink,mimeType").execute()
    m = _guard(meta)
    link = m.get("thumbnailLink")
    if not link or not str(m.get("mimeType", "")).startswith("image/"):
        return None
    from google.auth.transport.requests import AuthorizedSession
    res = AuthorizedSession(_creds()).get(link, timeout=10)
    if res.status_code != 200 or not res.content:
        return None
    return res.content, res.headers.get("Content-Type", "image/jpeg")


# ---------- 이름 규칙 ----------
_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_part(s: str, limit: int = 40) -> str:
    s = _BAD.sub(" ", str(s or "")).strip().replace("_", "-")
    s = re.sub(r"\s+", " ", s)
    return s[:limit].strip() or "-"


def safe_ext(ext: str) -> str:
    """확장자 정제: safe_part 로 금지 문자(: 등, NTFS 대체 스트림 방지) 제거, 공백 제거, 10자 이하, 소문자. 비면 ''."""
    e = safe_part(str(ext or "").lstrip("."), 10).replace(" ", "").lower()
    return "" if e in ("", "-") else "." + e


def build_request_filename(number: str, item: str, original: str, existing: list[str]) -> str:
    """신청번호_품목_원본파일명(_n).ext — 같은 이름이 있으면 _2, _3"""
    original = str(original or "")
    stem, ext = (original.rsplit(".", 1) if "." in original else (original, ""))
    base = "_".join([safe_part(number, 20), safe_part(item), safe_part(stem, 60)])
    ext = safe_ext(ext)
    name, n = base + ext, 2
    taken = set(existing)
    while name in taken:
        name = f"{base}_{n}{ext}"
        n += 1
    return name


def build_filename(evno: str, vendor: str, kind: str, amount, yymmdd: str, ext: str, existing: list[str]) -> str:
    """증빙번호_거래처_증빙종류_금액_YYMMDD(_n).ext (2026-11-30 사용자 결정). 거래처가 비면 그 칸을 뺀다.
    증빙번호가 건마다 달라 보통 겹치지 않지만, 같은 이름이 있으면 _2, _3. 적요는 넣지 않는다 (2026-10-20: 짧게, 내부 메모 노출 방지)"""
    amt = str(int(float(amount))) if str(amount).strip() not in ("", "None") else "0"
    head = [safe_part(evno, 40)] + ([safe_part(vendor, 20)] if str(vendor or "").strip() else [])
    base = "_".join(head + [safe_part(kind, 20), amt, yymmdd])
    ext = safe_ext(ext)
    name, n = base + ext, 2
    taken = set(existing)
    while name in taken:
        name = f"{base}_{n}{ext}"
        n += 1
    return name
