"""SECONDCare (caih-rfm): 의료인공지능센터 연구비 관리 시스템 - FastAPI 서버.

실행:  python main.py   (또는 run.bat)
"""
from __future__ import annotations

import json
import logging
import os
import sys
import re
from collections import defaultdict
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
import datetime as dt

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import settings  # noqa: E402  (외부 의존 없음: LEDGER_ENV 로 설정 파일 경로 결정)
load_dotenv(settings.ENV_PATH)  # 기본 app/.env, LEDGER_ENV 가 있으면 그 파일

import ai  # noqa: E402
import auth  # noqa: E402
import drive  # noqa: E402
import drive_move  # noqa: E402
import store  # noqa: E402
import chat_store  # noqa: E402

HOST, PORT = "127.0.0.1", int(os.environ.get("LEDGER_PORT", "8791"))
STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title=f"{settings.APP_NAME}: {settings.APP_FULL_NAME}")
log = logging.getLogger(settings.APP_SLUG)
try:
    chat_store.purge()  # 시작 때 오래된 채팅방 정리 (보관 방 제외)
except Exception as e:  # 채팅 저장소 문제로 앱이 안 뜨면 안 된다
    log.warning("chat purge failed: %s", e)


@app.exception_handler(store.LedgerLocked)
async def _locked(_: Request, e: store.LedgerLocked):
    return JSONResponse({"detail": str(e)}, status_code=423)


@app.exception_handler(store.NotFound)
async def _notfound(_: Request, e: store.NotFound):
    return JSONResponse({"detail": str(e)}, status_code=404)


@app.exception_handler(chat_store.ChatNotFound)
async def _chat_notfound(_: Request, e: chat_store.ChatNotFound):
    return JSONResponse({"detail": str(e)}, status_code=404)


@app.exception_handler(ai.AIError)
async def _ai_err(_: Request, e: ai.AIError):
    return JSONResponse({"detail": str(e)}, status_code=502)


@app.exception_handler(store.TooLarge)
async def _too_large(_: Request, e: store.TooLarge):
    return JSONResponse({"detail": str(e)}, status_code=413)


@app.exception_handler(store.EvidHasFile)
async def _has_file(_: Request, e: store.EvidHasFile):
    return JSONResponse({"detail": str(e)}, status_code=409)


@app.exception_handler(ValueError)
async def _bad(_: Request, e: ValueError):
    return JSONResponse({"detail": str(e)}, status_code=400)


@app.exception_handler(Exception)
async def _unhandled(request: Request, e: Exception):
    """예상하지 못한 오류: 콘솔에 traceback 을 남기고, 화면에는 읽을 수 있는 JSON detail (500)."""
    log.error("처리 중 오류: %s %s", request.method, request.url.path, exc_info=(type(e), e, e.__traceback__))
    msg = str(e).strip() or type(e).__name__
    return JSONResponse({"detail": f"서버 오류: {msg[:300]} (콘솔 창에 자세한 내용이 있습니다)"}, status_code=500)


# ---------- 로그인 (auth.py) ----------
# 로그인 없이 열 수 있는 경로. 나머지 화면은 /login 으로, /api/* 는 401 (아래 미들웨어)
PUBLIC_PREFIXES = ("/login", "/auth/", "/static/", "/favicon.ico")
# 이름이 없는 계정도 열 수 있는 경로 (최초 로그인 이름 입력)
NAME_FREE_PATHS = ("/welcome", "/api/me", "/api/me/name")


@app.middleware("http")
async def _require_login(request: Request, call_next):
    path = request.url.path
    user = auth.user_from_request(request)
    if user is None and not path.startswith(PUBLIC_PREFIXES):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "로그인이 필요합니다."}, status_code=401)
        return RedirectResponse("/login", status_code=302)
    if user:
        stored = store.user_name(user["email"]) if store.USE_DB else None
        master = auth.is_master(user["email"])
        user = {**user, "needs_name": store.USE_DB and not stored and not auth.bypass_email(), **({"name": stored} if stored else {}),
                "is_master": master, "role": "master" if master else (store.user_role(user["email"]) or "staff"),
                "home": store.user_home(user["email"]), "db": store.USE_DB}
        if user["needs_name"] and path not in NAME_FREE_PATHS and not path.startswith(PUBLIC_PREFIXES):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "이름을 먼저 입력하세요."}, status_code=403)
            return RedirectResponse("/welcome", status_code=302)
    store.set_author(user["email"] if user else None)
    request.state.user = user
    return await call_next(request)


@app.get("/welcome")
def welcome_page(request: Request):
    """최초 로그인: 이름 입력. 이미 이름이 있으면 메인으로."""
    user = request.state.user
    if not user or not user.get("needs_name"):
        return RedirectResponse("/enter", status_code=302)
    return _page("welcome.html")


@app.get("/enter")
def enter_page(request: Request, menu: str | None = None):
    """시작 화면 (연구비 / 인건비 / 신청). 기본 화면이 정해진 계정은 그 화면으로. ?menu=1 은 항상 시작 화면."""
    home = (request.state.user or {}).get("home") or ""
    if home in store.HOME_PATHS and menu is None:
        return RedirectResponse(store.HOME_PATHS[home], status_code=302)
    return _page("enter.html")


@app.post("/api/me/home")
def me_home(request: Request, body: dict):
    """기본 화면 저장 (fund/labor/request, 빈 값 = 메뉴). SQLite 모드만; xlsx 는 브라우저가 기억한다."""
    home = store.set_user_home(request.state.user["email"], body.get("home"))
    return {"home": home}


@app.post("/api/me/name")
def me_name(request: Request, body: dict):
    """최초 로그인 이름 저장 (1~20자). 저장 뒤 /api/me 와 상단 표시에 쓰인다."""
    user = request.state.user
    name = store.set_user_name(user["email"], body.get("name"))
    return {"email": user["email"], "name": name, "needs_name": False}


# ---------- 로그인 허용 계정 (마스터 전용, SQLite users 표; 2026-10-20) ----------
def _require_master(request: Request):
    user = request.state.user
    if not user or not user.get("is_master"):
        raise HTTPException(403, "마스터 계정(app/.env 의 LEDGER_ALLOWED_EMAILS)만 허용 계정을 관리할 수 있습니다.")
    return user


@app.get("/api/users")
def users_list(request: Request):
    """허용 계정 목록: 마스터(.env, 삭제 불가) + users 표의 허용 행. 이름은 로그인한 뒤에만 있다."""
    _require_master(request)
    names = store.author_names()
    masters = [{"email": e, "name": names.get(e, ""), "role": "master", "master": True, "added_at": None, "added_by": None} for e in auth.allowed_emails()]
    seen = {m["email"] for m in masters}
    rows = [{**u, "master": False} for u in store.allowed_users() if u["email"] not in seen]
    return {"users": masters + rows, "db": store.USE_DB}


@app.post("/api/users")
def users_add(request: Request, body: dict):
    me = _require_master(request)
    body = body or {}
    email, added = store.allow_email(body.get("email"), me["email"], body.get("role"), body.get("name", ""))
    if auth.is_master(email):
        return {"email": email, "added": False, "message": "마스터 계정은 이미 허용되어 있습니다."}
    return {"email": email, "added": added, "message": "" if added else "이미 허용된 계정입니다."}


@app.delete("/api/users/{email}")
def users_remove(request: Request, email: str):
    me = _require_master(request)
    e = store.disallow_email(email, set(auth.allowed_emails()), me["email"])
    return {"email": e, "removed": True}


@app.get("/login")
def login_page(request: Request):
    if auth.user_from_request(request):
        return RedirectResponse("/enter", status_code=302)
    return _page("login.html")


@app.get("/auth/login")
def auth_login():
    """구글 인증 페이지로. state 는 10분짜리 서명 쿠키."""
    try:
        url, state_token = auth.login_url()
    except auth.AuthError as e:
        return RedirectResponse(f"/login?err=config&msg={_q(str(e))}", status_code=302)
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(auth.STATE_COOKIE, state_token, max_age=600, httponly=True, samesite="lax")
    return resp


@app.get("/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if state.startswith(("drive.", drive.MOVE_STATE_HEAD)):  # 드라이브 연결·계정 이전의 콜백 (같은 리다이렉트 URI 를 쓴다. drive.connect_url)
        return _drive_callback(request, auth.verify(request.cookies.get(auth.STATE_COOKIE)) or {}, code, state, error)
    if error or not code:
        return RedirectResponse(f"/login?err=cancel", status_code=302)
    try:
        user = auth.finish_login(code, state, request.cookies.get(auth.STATE_COOKIE))
    except auth.AuthError as e:
        return RedirectResponse(f"/login?err=config&msg={_q(str(e))}", status_code=302)
    except Exception as e:  # 토큰 교환 실패 등
        log.error("구글 로그인 실패: %s", e)
        return RedirectResponse(f"/login?err=google&msg={_q(str(e)[:200])}", status_code=302)
    if not auth.is_allowed(user["email"]):
        resp = RedirectResponse(f"/login?err=denied&email={_q(user['email'])}", status_code=302)
        resp.delete_cookie(auth.STATE_COOKIE)
        return resp
    resp = RedirectResponse("/enter", status_code=302)
    resp.set_cookie(auth.COOKIE, auth.session_token(user["email"], user["name"]), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    resp.delete_cookie(auth.STATE_COOKIE)
    return resp


def _drive_callback(request: Request, saved: dict, code: str, state: str, error: str):
    """드라이브 연결 콜백. /auth/ 는 로그인 없이 열리는 경로라 여기서 로그인을 다시 확인한다. 결과는 /fund?drive=… 로 알린다."""
    if not auth.user_from_request(request):
        return RedirectResponse("/login", status_code=302)
    try:
        if (request.state.user or {}).get("role") == "researcher":
            raise drive.DriveError("드라이브 연결은 담당자 이상만 바꿀 수 있습니다.")
        if saved.get("state") != state:  # 쿠키 없음: 10분 초과, 또는 앱을 연 주소와 리다이렉트 주소의 호스트가 다름
            raise drive.DriveError("연결 요청이 만료되었습니다. 다시 시도하세요. (앱 주소가 구글에 등록한 리다이렉트 주소와 같은지도 확인하세요)")
        if error == "access_denied":
            raise drive.DriveError("접근이 거부되었습니다. Google Cloud 콘솔의 '대상 → 테스트 사용자'에 이 계정을 추가했는지 확인하세요.")
        if error or not code:
            raise drive.DriveError("로그인이 완료되지 않았습니다. 다시 시도하세요.")
        drive.finish_connect(code, state, saved.get("verifier"))
        resp = RedirectResponse("/fund?drive=" + ("move" if state.startswith(drive.MOVE_STATE_HEAD) else "ok"), status_code=302)
    except drive.DriveError as e:
        resp = RedirectResponse(f"/fund?drive=err&msg={_q(str(e))}", status_code=302)
    resp.delete_cookie(auth.STATE_COOKIE)
    return resp


@app.post("/auth/logout")
def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.get("/api/me")
def me(request: Request):
    """로그인 사용자 (상단 표시용)."""
    return request.state.user


def _q(v: str) -> str:
    from urllib.parse import quote
    return quote(v, safe="")


def _page(name: str):
    """정적 HTML 에 버전 쿼리(?v=파일 mtime)를 붙여 보낸다. 코드를 바꿔도 브라우저가 옛 JS/CSS 를 쓰는 일을 막는다 (2026-10-20)."""
    from fastapi.responses import HTMLResponse
    html = (STATIC / name).read_text(encoding="utf-8")

    def ver(m):
        f = STATIC / m.group(1)
        v = int(f.stat().st_mtime) if f.exists() else 0
        return f'/static/{m.group(1)}?v={v}"'
    html = re.sub(r'/static/([\w.-]+\.(?:js|css))"', ver, html)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
def index():
    """진입 라우터 (2026-10-21): 화면이 아니라 시작 화면으로 보낸다. 역할이 생기면 /enter 가 역할에 맞는 버튼만 보여 준다."""
    return RedirectResponse("/enter", status_code=302)


@app.get("/fund")
def ledger_page():
    """연구비 화면 (대시보드·집행·품의·예산·적립·태그·재원)."""
    return _page("index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """링크 태그를 읽지 않는 요청(북마크 등)도 같은 아이콘을 받는다."""
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


@app.get("/labor")
def labor_page():
    """인건비 화면: 같은 페이지, 주소로 모드 전환."""
    return _page("index.html")


@app.get("/request")
def request_page():
    """신청 화면: 같은 페이지, 주소로 모드 전환 (2026-10-21: / 는 라우터)."""
    return _page("index.html")


@app.post("/api/undo")
def undo_last(body: dict | None = None):
    """직전 저장을 되돌림 (삭제·확정 취소·상태 변경 토스트의 '되돌리기'). body.write_id 가 직전 쓰기와 다르면 거부."""
    return store.undo_last((body or {}).get("write_id"))


@app.get("/api/meta")
def meta():
    """가벼운 상태 확인: 파일 수정 시각 (다른 창·MCP 변경 감지용) + 소모품 구매처 목록·이용 가능 여부·안내 (연구원 화면은 설정 API를 쓰지 않음)."""
    return {"mtime": store.data_stamp(), "write_id": store.last_write_id(), "year": store.ledger_year(),
            "exec_status_labels": store.EXEC_STATUS_LABEL, **store.supplier_meta()}


@app.get("/api/year")
def year_get():
    """조회 장부 연도와 있는 연도 목록 (장부 파일 하나 = 한 해)."""
    return {"year": store.ledger_year(), "years": store.ledger_years()}


@app.post("/api/year")
def year_set(body: dict, request: Request):
    """조회 장부 연도 전환. body.create 가 참이면 그 연도 장부를 새로 만들고(기준 정보만 복사) 전환한다. 연구원은 못 바꾼다."""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") == "researcher":
        raise HTTPException(403, "장부 연도는 담당자 이상만 바꿀 수 있습니다.")
    if body.get("create"):
        store.create_year(body.get("year"))
    store.set_year(body.get("year"))
    return year_get()


@app.middleware("http")
async def _write_id_header(request: Request, call_next):
    """쓰기 요청 뒤 직전 쓰기 ID를 헤더로 전달 (토스트 '되돌리기'가 자기 변경만 되돌리도록)."""
    response = await call_next(request)
    if request.method in ("POST", "PUT", "DELETE") and request.url.path.startswith("/api/"):
        wid = store.last_write_id()
        if wid:
            response.headers["X-Write-Id"] = wid
    return response


@app.post("/api/exec/batch")
def exec_batch(body: dict):
    """편집 모드 일괄 저장 (전부 성공 또는 전부 취소)."""
    return store.exec_batch(body.get("creates") or [], body.get("updates") or [], body.get("deletes") or [])


@app.post("/api/labor/batch")
def labor_batch(body: dict):
    """지급 원장 편집 모드 일괄 저장 (전부 성공 또는 전부 취소)."""
    return store.labor_batch(body.get("creates") or [], body.get("updates") or [], body.get("deletes") or [])


@app.post("/api/labor/bulk")
def labor_bulk(body: dict):
    return store.labor_bulk(body.get("rows") or [], bool(body.get("skip_dup")))


@app.post("/api/labor/{row}/action")
def labor_action(row: int, body: dict):
    return store.labor_action(row, body.get("action", ""), body.get("pay_date"), body.get("expect"))


@app.get("/api/all")
def all_data():
    data = store.read_all()
    data["dashboard"] = build_dashboard(data)
    return data


def excluded_reason(r: dict, funds: set, items) -> str:
    """예산 집계 제외 사유 (웹 isExcludedExec 와 같은 규칙): 재원 시트에 없는 재원(외부 지급처 인건비 등) 또는 BUDGET_ITEMS 밖 예산목. 집계 대상이면 ''."""
    out = []
    if r.get("재원") not in funds:
        out.append("재원 목록 밖")
    if r.get("예산목") not in items:
        out.append("예산목 목록 밖")
    return " · ".join(out)


def build_dashboard(data: dict) -> dict:
    """웹 대시보드와 같은 집계 범위: 재원 시트의 재원 × BUDGET_ITEMS 예산목만 table 에 집계.
    목록 밖 집행(전체)과 대기 품의는 excluded.exec / excluded.req 로 따로 돌려주고 합계는 excluded_total.
    monthly·vendors·unpaid_count·tag_table 은 웹과 같이 전체 집행 기준 (예산 집계만 제외)."""
    items = list(store.BUDGET_ITEMS)
    all_funds = [f["재원코드"] for f in data["funds"] if f.get("재원코드")]
    fund_set = set(all_funds)  # 재원 시트의 재원이면 '목록 밖'이 아님 (잔액 미관리 재원 포함)
    untracked = {f["재원코드"] for f in data["funds"] if f.get("재원코드") and (f.get("잔액미관리") or "").upper() == "Y"}
    funds = [f for f in all_funds if f not in untracked]  # 예산 집계 대상 = 잔액을 관리하는 재원
    pool = {f["재원코드"] for f in data["funds"] if f.get("재원코드") and (f.get("종류") or store.FUND_TYPE_DEFAULT) == store.FUND_TYPE_POOL}
    deposits = {f: 0.0 for f in funds}  # 공금: 예산변동 '입금' 합계 (예산목 구분 없음)
    for r in data["budget"]:
        if r["재원"] in pool:
            deposits[r["재원"]] += r.get("입금") or 0

    budget = {f: {i: 0.0 for i in items} for f in funds}
    for r in data["budget"]:
        if r["재원"] in budget:
            for i in items:
                budget[r["재원"]][i] += r.get(i) or 0

    spent = {f: {i: 0.0 for i in items} for f in funds}
    monthly = defaultdict(lambda: defaultdict(float))  # fund -> 'YYYY-MM' -> amt
    vendors = defaultdict(float)
    unpaid = 0
    excluded = {"exec": [], "req": []}
    for r in store.active_exec(data["exec"]):  # 취소 건은 모든 집계에서 뺀다 (2026-10-19)
        f, i = r["재원"], r["예산목"]
        why = excluded_reason(r, fund_set, items)
        if why:
            excluded["exec"].append({"거래번호": r.get("거래번호"), "원인발생일": r.get("원인발생일"), "재원": f, "예산목": i,
                                     "금액": r["금액"], "거래처": r.get("거래처"), "사유": why, "_row": r.get("_row")})
        elif f in spent:  # 잔액 미관리 재원의 집행은 예산 집계에 넣지 않는다 (집계 제외 목록에도 없음)
            spent[f][i] += r["금액"]
        if r["원인발생일"]:
            monthly[f][r["원인발생일"][:7]] += r["금액"]
        if r["거래처"]:
            vendors[r["거래처"]] += r["금액"]
        if not r["지출완료일"]:
            unpaid += 1

    pending = {f: {i: 0.0 for i in items} for f in funds}
    for r in data["req"]:
        if r["상태"] != "대기":
            continue
        why = excluded_reason(r, fund_set, items)
        if why:
            excluded["req"].append({"품의번호": r.get("품의번호"), "원인발생일": r.get("원인발생일"), "재원": r["재원"], "예산목": r["예산목"],
                                    "금액": r["금액"], "거래처": r.get("거래처"), "사유": why, "_row": r.get("_row")})
        elif r["재원"] in pending:
            pending[r["재원"]][r["예산목"]] += r["금액"]

    table = []
    for f in funds:
        if f in pool:  # 공금: 예산목 구분 없이 재원 잔액 한 줄
            b, s, p = deposits[f], sum(spent[f].values()), sum(pending[f].values())
            if b or s or p:
                table.append({"재원": f, "예산목": "(공금 잔액)", "예산현액": b, "집행액": s, "잔액": b - s,
                              "집행률": (s / b) if b else None, "품의대기": p, "가용잔액": b - s - p})
            continue
        for i in items:
            b, s, p = budget[f][i], spent[f][i], pending[f][i]
            if b == 0 and s == 0 and p == 0:
                continue
            table.append({"재원": f, "예산목": i, "예산현액": b, "집행액": s, "잔액": b - s,
                          "집행률": (s / b) if b else None, "품의대기": p, "가용잔액": b - s - p})
    # 태그 집계: 집행내역(적립 선결제 건 제외) + 적립금 사용
    linked = {r["연결거래번호"] for r in data["deposit"] if r.get("연결거래번호")}
    tag_rows = [(r["태그"], r["원인발생일"], r["금액"]) for r in store.active_exec(data["exec"]) if r["거래번호"] not in linked]
    tag_rows += [(r["태그"], r["일자"], r["금액"]) for r in data["deposit"] if r["구분"] == "사용"]  # 구분 '적립'/'사용' 외 행은 집계 제외
    tag_cat = {t["태그명"]: t["분류"] for t in data.get("tags", [])}
    tag_table = {}
    for t, d, amt in tag_rows:
        t = t or "(태그 없음)"
        e = tag_table.setdefault(t, {"태그": t, "분류": tag_cat.get(t, ""), "금액": 0.0, "건수": 0, "월별": defaultdict(float)})
        e["금액"] += amt or 0
        e["건수"] += 1
        if d:
            e["월별"][d[:7]] += amt or 0
    for e in tag_table.values():
        e["월별"] = dict(sorted(e["월별"].items()))
    return {
        "funds": funds,
        "table": table,
        "excluded": excluded,
        "excluded_total": {"exec": sum(x["금액"] or 0 for x in excluded["exec"]), "exec_count": len(excluded["exec"]),
                           "req": sum(x["금액"] or 0 for x in excluded["req"]), "req_count": len(excluded["req"])},
        "tag_table": sorted(tag_table.values(), key=lambda e: (e["분류"], e["태그"])),
        "monthly": {f: dict(sorted(m.items())) for f, m in monthly.items()},
        "vendors": sorted(vendors.items(), key=lambda x: -x[1])[:15],
        "unpaid_count": unpaid,
    }


# ---------- 신청 / 주문 / 신청 첨부 ----------
@app.post("/api/request/convert")
def request_convert(body: dict):
    """body: {rows: [신청 _row...], expects: [{신청번호, _snapshot?}...], extra: {품의 열..., amount_override?}} → {req, numbers, 품의번호, order}
    주문에 묶인 신청은 같은 주문의 미전환 신청 전부를 함께 (주문 1건 = 품의 1건), 금액 기본 = 주문 결제금액."""
    return store.request_convert(body.get("rows") or [], body.get("extra") or {}, body.get("expects"))


@app.post("/api/request/batch-action")
def request_batch_action(body: dict):
    """일괄 결재: body {rows: [{row, expect}], action: approve|reject|unapprove|reopen, extra: {결재인?, 결재일?, 사유?}}.
    한 번 저장 · 전부 성공 또는 전부 취소. → {action, count, items, numbers}"""
    return store.request_batch_action(body.get("rows") or [], body.get("action") or "", body.get("extra") or {})


@app.post("/api/request/{row}/action")
def request_action(row: int, body: dict):
    """body: {action: approve|reject|unapprove|reopen, extra: {결재인?, 결재일?, 사유?}, expect}"""
    return store.request_action(row, body.get("action") or "", body.get("extra") or {}, body.get("expect"))


@app.get("/api/request/order-sheet/{order_row}")
def request_order_sheet(order_row: int):
    """발주서 데이터 (독자 = 공급처): {order, lines, internal, totals: {공급가합계, 부가세, 총액}, total, vat_total,
    header: {발주기관, 공급처, 배송지, 담당자}, settings: {발주처, 배송지, 담당자}(이전 이름, 호환)}.
    발주기관 = 설정 REQUEST_BUYER(우리 센터), 공급처 = 주문 구매처(order.거래처). 신청번호는 internal 에만 (적립금 정보 없음)."""
    data = store.order_sheet(order_row)
    buyer, ship, contact = settings.get("REQUEST_BUYER"), settings.get("REQUEST_SHIP_TO"), settings.get("REQUEST_CONTACT")
    data["header"] = {"발주기관": buyer, "공급처": data["order"].get("거래처") or "", "배송지": ship, "담당자": contact}
    data["settings"] = {"발주처": buyer, "배송지": ship, "담당자": contact}
    return data


@app.post("/api/order/create")
def order_create(body: dict):
    """body: {rows: [소모품 신청 _row...], expects: [...], extra: {주문일?, 구매처?(또는 거래처), vendor_override?, 결제금액?, 적립금사용?, 사용자?, 태그?, 비고?}}
    → {order, deposit, numbers, warnings: [..]} (warnings: 결제금액 > 주문금액, 적립금 잔액 음수 — 저장은 됨)"""
    return store.order_create(body.get("rows") or [], body.get("extra") or {}, body.get("expects"))


@app.post("/api/order/{row}/action")
def order_action(row: int, body: dict):
    """body: {action: deliver|undeliver|cancel, extra: {배송일?}, expect}. cancel → {cancelled, deposit_removed, deposit_missing, released}"""
    return store.order_action(row, body.get("action") or "", body.get("extra") or {}, body.get("expect"))


@app.get("/api/ratt/thumb/{file_id:path}")
def ratt_thumb(file_id: str):
    return evidence_thumb(file_id)


@app.get("/api/ratt/{number}")
def ratt_list(number: str):
    items = store.ratt_for(number)
    for it in items:
        it["url"] = drive.file_url(it["드라이브파일ID"]) if it.get("드라이브파일ID") else ""
    return {"items": items, "drive": drive.status()}


@app.post("/api/ratt/{number}")
async def ratt_upload(number: str, files: list[UploadFile] = File(...), note: str = Form(""), expect: str = Form("")):
    """여러 파일을 드라이브 SecondCare/YYYY/기타증빙/신청/신청번호 에 올리고 신청첨부 시트에 기록 (실패 시 올린 파일은 휴지통).
    규칙: 신청·반려·승인 상태만, 파일당 25MB, 신청 1건에 20개·합계 100MB (넘으면 413).
    expect (선택, JSON 문자열 {신청번호, _snapshot}): 열린 패널이 보던 행과 다르면 404 (오래된 패널에서 올리기 방지)."""
    exp = None
    if expect.strip():
        try:
            exp = json.loads(expect)
        except ValueError:
            raise HTTPException(400, "expect 형식이 올바르지 않습니다 (JSON).") from None
    store.ratt_precheck(number)  # 없는 신청·올릴 수 없는 상태는 파일을 읽기 전에 거부
    blobs = []
    for f in files:  # 크기 검사를 먼저 전부 수행 (중간 실패로 고아 파일이 생기지 않도록)
        data = await f.read()
        if len(data) > 25 * 1024 * 1024:
            raise HTTPException(413, f"{f.filename}: 25MB 를 넘습니다. 아무것도 올리지 않았습니다.")
        if not data:
            raise HTTPException(400, f"{f.filename}: 빈 파일입니다.")
        blobs.append((f, data))
    rec = store.ratt_precheck(number, len(blobs), sum(len(d) for _, d in blobs), exp if isinstance(exp, dict) else None)
    folder = drive.ensure_folder(drive.request_parts(store.ledger_year(), number))
    existing = store.ratt_names(number)
    items, uploaded = [], []
    try:
        for f, data in blobs:
            name = drive.build_request_filename(number, rec.get("품목") or "", f.filename or "", existing)
            existing.append(name)
            up = drive.upload(folder, name, data, f.content_type or "")
            uploaded.append(up["id"])
            items.append({"신청번호": number, "파일명": name, "원본파일명": f.filename or "", "드라이브파일ID": up["id"],
                          "크기": up["size"], "업로드일": dt.date.today().isoformat(), "비고": note})
        saved = store.ratt_add(items, folder["url"])
    except Exception:
        for fid in uploaded:  # 이번 요청에서 올린 파일은 되돌림(휴지통)
            try:
                drive.trash(fid)
            except Exception:
                pass
        raise
    for it in saved:
        it["url"] = drive.file_url(it["드라이브파일ID"])
    return {"items": saved, "folder": folder}


def ratt_delete(row: int, body: dict | None = None):
    """body: {expect, extra: {admin?}} — 승인된 신청의 첨부는 admin=true(담당자 화면)일 때만. admin 은 화면 구분이며 보안 장치가 아님."""
    body = body or {}
    rec = store.ratt_delete(row, body.get("expect"), bool((body.get("extra") or {}).get("admin")))
    try:
        drive.trash(rec.get("드라이브파일ID") or "")
    except drive.DriveError as e:
        return {"ok": True, "warning": f"장부에서는 지웠지만 드라이브 휴지통 이동 실패: {e}"}
    return {"ok": True}


# ---------- AI 채팅방 (사용자별, app/chats.sqlite) ----------
def _chat_owner(request: Request) -> str:
    return ((request.state.user or {}).get("email") or "local").lower()


@app.get("/api/chats")
def chats_list(request: Request):
    """내 채팅방 목록 (최근 활동순). 보관하지 않은 방은 마지막 메시지 7일 뒤 자동 삭제."""
    return chat_store.list_chats(_chat_owner(request))


@app.post("/api/chats")
def chats_create(request: Request, body: dict | None = None):
    return chat_store.create_chat(_chat_owner(request), str((body or {}).get("title") or ""))


@app.patch("/api/chats/{chat_id}")
def chats_update(request: Request, chat_id: int, body: dict):
    """body: {title?: str, kept?: bool}"""
    return chat_store.update_chat(_chat_owner(request), chat_id, body.get("title") if "title" in body else None,
                                  bool(body["kept"]) if "kept" in body else None)


@app.delete("/api/chats/{chat_id}")
def chats_delete(request: Request, chat_id: int):
    chat_store.delete_chat(_chat_owner(request), chat_id)
    return {"ok": True}


@app.get("/api/chats/{chat_id}/messages")
def chats_messages(request: Request, chat_id: int):
    return chat_store.messages(_chat_owner(request), chat_id)


@app.post("/api/chats/{chat_id}/messages")
def chats_ask(request: Request, chat_id: int, body: dict):
    """질문 → 모델 → 답 저장. 반환: {answer, proposals, calls, usage, message, chat}."""
    return ai.chat_in_room(_chat_owner(request), chat_id, str(body.get("content") or ""))


@app.post("/api/chats/{chat_id}/notes")
def chats_note(request: Request, chat_id: int, body: dict):
    """제안 처리 알림([알림] 제안 p1 저장됨 등)을 사용자 메시지로 남긴다 (모델 이력에 포함, 화면에는 작게)."""
    return chat_store.add_message(_chat_owner(request), chat_id, "user", str(body.get("content") or ""), note=True)



@app.post("/api/{kind}")
def create(kind: str, rec: dict):
    _kind(kind)
    if kind in ("order", "ratt"):
        raise HTTPException(400, "주문은 '주문 생성'(/api/order/create), 첨부는 파일 업로드로 추가하세요.")
    return store.create(kind, rec)


@app.put("/api/{kind}/{row}")
def update(kind: str, row: int, body: dict):
    """body: 레코드 자체, 또는 {"rec": {...}, "expect": {식별열: 값}, "extra": {...}} (expect 는 행 밀림 감지용).
    신청: extra.keep_approval=true 면 승인된 신청의 품목·금액 등을 바꿔도 승인 유지, 아니면 '신청'으로 되돌리고 결과에 reapproval: true."""
    _kind(kind)
    # 신형: {"rec": {...}, "expect": {...}, "extra": {...}} / 구형(예전 화면 캐시): 레코드 자체
    if isinstance(body.get("rec"), dict):
        rec, expect, extra = body.get("rec"), body.get("expect"), body.get("extra")
    else:
        rec, expect, extra = body, None, None
    before = None
    if kind in ("exec", "deposit"):  # 파일명에 들어가는 열이 바뀌면 그 건의 증빙 파일 이름을 따라 바꾼다
        before = next((r for r in store.read_all()[kind] if r["_row"] == row), None)
    out = store.update(kind, row, rec, expect, extra if isinstance(extra, dict) else None)
    if before is not None:
        cols = ("거래처", "금액")
        number = out.get(store.DEP_NO if kind == "deposit" else "거래번호") or before.get(store.DEP_NO if kind == "deposit" else "거래번호")
        if number and any(store._norm_cmp(c, out.get(c)) != store._norm_cmp(c, before.get(c)) for c in cols):
            try:
                out["_renamed"] = sync_evidence_names(number)
            except Exception as e:  # 장부는 이미 저장됨. 이름 변경 실패는 알림만
                out["_rename_error"] = str(e)
    return out


_YYMMDD_RE = re.compile(r"_(\d{6})(?:_\d{1,2})?(?:\.[^.]*)?$")  # 끝의 _n 은 같은 이름 번호 (6자리 금액을 날짜로 읽지 않게 두 자리까지)


def sync_evidence_names(number: str) -> int:
    """한 건(거래번호·적립번호)의 증빙 파일 이름을 현재 규칙(증빙번호_거래처_증빙종류_금액_YYMMDD)으로 다시 만든다.
    날짜 부분은 기존 이름의 YYMMDD 를 유지(없으면 원인발생일·일자), 확장자도 유지. 바뀐 파일 수 반환."""
    subj = store.evidence_subject(number)
    if subj is None:
        return 0
    rec, is_dep = subj["rec"], subj["kind"] == "deposit"
    base_date = (rec["일자"] if is_dep else rec["원인발생일"]) or dt.date.today().isoformat()
    items = [e for e in store.evidence_for(number) if e.get("드라이브파일ID")]
    st = drive.status()
    if not items or not (st.get("connected") or st.get("mock")) or drive.moving():
        return 0
    n = 0
    names = [e["파일명"] for e in items]
    for e in items:
        cur = str(e.get("파일명") or "")
        m = _YYMMDD_RE.search(cur)
        yymmdd = m[1] if m else base_date[2:4] + base_date[5:7] + base_date[8:10]
        ext = cur.rsplit(".", 1)[-1] if "." in cur else ""
        others = [x for x in names if x != cur]
        new = drive.build_filename(e.get("증빙번호") or number, rec["거래처"], e["증빙종류"] or "", rec["금액"], yymmdd, ext, others)
        if new == cur:
            continue
        got = drive.rename(e["드라이브파일ID"], new)
        store.evidence_set_file(e["_row"], new, got["id"] if got["id"] != e["드라이브파일ID"] else None)
        names[names.index(cur)] = new
        n += 1
    return n


@app.delete("/api/{kind}/{row}")
def delete(kind: str, row: int, body: dict | None = None):
    if kind == "evidence":  # 경로 매칭 순서상 여기로 먼저 들어오므로 전용 처리(드라이브 휴지통 이동)로 위임
        return evidence_delete(row, body)
    if kind == "ratt":  # 신청 첨부도 같은 방식
        return ratt_delete(row, body)
    _kind(kind)
    body = body or {}
    res = store.delete(kind, row, body.get("expect"), bool(body.get("cascade"))) or {}
    failed = 0
    for fid in res.get("trash") or []:  # 신청을 첨부와 함께 지운 경우 드라이브 파일도 휴지통으로
        try:
            drive.trash(fid)
        except Exception:
            failed += 1
    if failed:
        return {"ok": True, "warning": f"장부에서는 지웠지만 첨부 {failed}건의 드라이브 휴지통 이동 실패"}
    return {"ok": True}


@app.get("/api/budget/next-round")
def budget_next_round(fund: str = ""):
    return {"round": store.next_budget_round(fund) if fund else "당초"}


@app.post("/api/req/{row}/to-exec")
def req_to_exec(row: int, body: dict):
    return store.req_to_exec(row, body.get("extra") or {}, body.get("expect"))


# ---------- AI ----------
@app.get("/api/ai/status")
def ai_status():
    return {"enabled": ai.enabled(), "model": ai.model(), "provider": ai.provider()}


# ---------- 설정 (관리 패널) ----------
@app.get("/api/settings")
def get_settings():
    return {"values": settings.masked()}


@app.put("/api/settings")
def put_settings(body: dict):
    vals = settings.save(body or {})
    return {"values": vals, "status": {"enabled": ai.enabled(), "model": ai.model(), "provider": ai.provider()},
            "request": store.supplier_meta()}


@app.post("/api/settings/test")
def test_settings(body: dict | None = None):
    """body 에 후보 설정값이 오면 저장하지 않고 임시 적용해 테스트한다 (성공 시 클라이언트가 저장)."""
    body = body or {}
    saved = {k: os.environ.get(k) for k in settings.FIELDS}
    try:
        for k, v in body.items():
            if k not in settings.FIELDS:
                continue
            v = str(v or "").strip()
            if settings.FIELDS[k][1] and v in ("", "__clear__"):
                continue  # 비밀값은 비우면 기존 유지
            os.environ[k] = v
        return {"ok": True, "message": ai.test_connection()}
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@app.get("/readme")
def readme():
    """사용 안내(README)를 브라우저에서 읽을 수 있게 제공."""
    from fastapi.responses import HTMLResponse
    import html as _html
    md = (Path(__file__).resolve().parent / "README.md").read_text(encoding="utf-8")
    body = _html.escape(md)
    return HTMLResponse(f"""<!doctype html><html lang=ko><head><meta charset=utf-8><title>사용 안내</title><link rel=icon href=/static/favicon.svg type=image/svg+xml>
<style>body{{font-family:Pretendard,'Malgun Gothic',sans-serif;max-width:900px;margin:30px auto;padding:0 20px;line-height:1.6}}pre{{white-space:pre-wrap;font:inherit}}</style></head>
<body><p><a href="/">← 앱으로</a></p><pre id="md">{body}</pre>
<script>const el=document.getElementById('md');const h=location.hash.slice(1);if(h){{const i=el.textContent.indexOf('드라이브 OAuth');}}</script></body></html>""")


@app.post("/api/ai/extract")
async def ai_extract(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(413, "파일이 너무 큽니다 (20MB 이하).")
    return ai.extract_receipt(data, file.content_type or "")


@app.post("/api/ai/suggest")
def ai_suggest(body: dict):
    return ai.suggest(body.get("rec") or {}, body.get("kind") or "exec")


@app.post("/api/ai/report")
def ai_report(body: dict):
    return {"report": ai.report(body.get("fund") or "", body.get("year") or "", body.get("month") or "", body.get("style") or "monthly")}


# ---------- 집행 단계 처리 / 증빙 ----------
@app.exception_handler(drive.DriveError)
async def _drive_err(_: Request, e: drive.DriveError):
    return JSONResponse({"detail": str(e)}, status_code=502)


@app.post("/api/exec/{row}/action")
def exec_action(row: int, body: dict):
    """body: {action: claim|complete|fix|unfix, expect: {...}, extra: {사유}} — fix 는 extra.사유 필수, fix·unfix 는 보완이력에 기록"""
    return store.exec_action(row, body.get("action") or "", body.get("expect"), body.get("extra") if isinstance(body.get("extra"), dict) else None)


@app.post("/api/deposit/{row}/action")
def deposit_action(row: int, body: dict):
    """body: {action: order|pay|receive|unorder|unpay|unreceive, expect: {...}} — 적립금 사용 행의 발주·결제·수령 단계"""
    return store.deposit_action(row, body.get("action") or "", body.get("expect"))


@app.get("/api/drive/status")
def drive_status():
    return drive_move.status()


@app.post("/api/drive/move")
def drive_move_start(request: Request):
    """새 계정 동의가 끝난 뒤(상태 ready) 파일 이전을 시작하거나, 오류로 멈춘 이전을 이어서 한다. 진행은 /api/drive/status 의 move."""
    _drive_admin(request)
    return drive_move.start()


@app.post("/api/drive/move/cancel")
def drive_move_cancel(request: Request):
    _drive_admin(request)
    return drive_move.cancel()


@app.post("/api/drive/move/dismiss")
def drive_move_dismiss(request: Request):
    _drive_admin(request)
    return drive_move.dismiss()


def _drive_admin(request: Request):
    """드라이브 연결은 앱 전체가 쓰는 토큰을 바꾼다: 연구원은 못 한다."""
    if (getattr(request.state, "user", None) or {}).get("role") == "researcher":
        raise HTTPException(403, "드라이브 연결은 담당자 이상만 바꿀 수 있습니다.")


@app.post("/api/drive/client-secret")
async def drive_client_secret(request: Request, file: UploadFile = File(...)):
    # 구글 로그인도 이 파일을 쓴다: 잘못 올리면 아무도 로그인하지 못한다. 마스터, 또는 로그인 우회(로컬 1인) 모드만
    if not ((getattr(request.state, "user", None) or {}).get("is_master") or auth.bypass_email()):
        raise HTTPException(403, "OAuth 클라이언트는 마스터 계정만 바꿀 수 있습니다 (구글 로그인도 이 파일을 씁니다).")
    drive.save_client_secret(await file.read())
    return drive.status()


@app.post("/api/drive/connect")
def drive_connect(request: Request, body: dict | None = None):
    """구글 동의 화면 주소 {url}. 화면이 그 주소로 이동하고, 구글은 /auth/callback 으로 돌아온다 (_drive_callback).
    body.move 가 참이면 옮겨 갈 새 계정의 동의 (drive_move)."""
    _drive_admin(request)
    if drive.mock():
        return drive.status()
    import time
    url, state, verifier = drive.connect_url(move=bool((body or {}).get("move")))
    resp = JSONResponse({"url": url})
    resp.set_cookie(auth.STATE_COOKIE, auth.sign({"state": state, "verifier": verifier, "exp": int(time.time()) + 600}),
                    max_age=600, httponly=True, samesite="lax")
    return resp


@app.post("/api/drive/disconnect")
def drive_disconnect(request: Request):
    _drive_admin(request)
    return drive.disconnect()


@app.get("/api/evidence/thumb/{file_id:path}")
def evidence_thumb(file_id: str):
    """증빙 이미지 썸네일. 모의 모드는 로컬 파일, 드라이브는 thumbnailLink. 이미지 아님·오류는 204 (화면은 확장자 칩)."""
    from fastapi.responses import Response
    try:
        got = drive.thumbnail(file_id)
    except Exception:
        got = None
    if not got:
        return Response(status_code=204)
    data, mime = got
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/evidence/{number}")
def evidence_list(number: str):
    """증빙 목록. 드라이브가 연결돼 있으면 파일의 현재 이름을 반영하고(바뀌면 장부도 수정) 없는 파일은 missing 으로 표시."""
    st = drive.status()
    live = (st.get("connected") or st.get("mock")) and not drive.moving()  # 이전 중에는 맞추지 않는다 (새 계정에는 옛 파일이 없어 행이 지워진다)
    items = store.evidence_sync(number, drive.file_meta)["items"] if live else store.evidence_for(number)
    for it in items:
        it["url"] = drive.file_url(it["드라이브파일ID"]) if it.get("드라이브파일ID") else ""
    return {"items": items, "drive": drive.status()}


def _evid_parts(number: str, rec: dict, is_dep: bool) -> list[str]:
    """증빙 폴더 자리: SecondCare/장부연도/연구비/과제코드/거래번호 또는 …/적립금/거래처코드/적립번호."""
    year = store.ledger_year()
    return drive.deposit_parts(year, number) if is_dep else drive.exec_parts(year, rec["재원"], number)


def _evid_folder_and_name(number: str, kind: str, ext: str) -> tuple[dict, dict, str]:
    """한 거래(거래번호·적립번호)의 증빙 폴더와 다음 증빙번호의 규칙 이름(증빙번호_거래처_종류_금액_YYMMDD) → (행, 폴더, 이름)."""
    subj = store.evidence_subject(number)
    if subj is None:
        raise HTTPException(404, f"{number}: 집행 또는 적립금 행을 찾을 수 없습니다.")
    rec, is_dep = subj["rec"], subj["kind"] == "deposit"
    d = (rec["일자"] if is_dep else rec["원인발생일"]) or dt.date.today().isoformat()
    yymmdd = d[2:4] + d[5:7] + d[8:10]
    folder = drive.ensure_folder(_evid_parts(number, rec, is_dep))
    name = drive.build_filename(store.evidence_next_numbers(number, 1)[0], rec["거래처"], kind, rec["금액"], yymmdd, ext, store.evidence_names(number))
    return rec, folder, name


@app.post("/api/evidence/{number}/copy")
def evidence_copy(number: str, body: dict):
    """증빙 파일을 다른 거래들에 복사한다 (2026-10-20: 사전결재안처럼 한 문서가 여러 거래의 증빙일 때).
    body: {row: 증빙 시트 행, targets: ["2026-AX-003", ...]} → 거래마다 파일을 그 폴더로 복사(이름은 그 거래 기준)하고 독립된 증빙 항목을 만든다.
    → {copied: [{거래번호, 증빙번호, 파일명}], errors: [..]}"""
    src = next((e for e in store.evidence_for(number) if e["_row"] == int(body.get("row") or 0)), None)
    if src is None or not src.get("드라이브파일ID"):
        raise HTTPException(404, "복사할 증빙(파일 있는 항목)을 찾을 수 없습니다.")
    targets = [str(t).strip() for t in (body.get("targets") or []) if str(t).strip()]
    if not targets:
        raise HTTPException(400, "복사할 거래번호를 입력하세요.")
    st = drive.status()
    if not (st.get("connected") or st.get("mock")):
        raise HTTPException(400, "구글 드라이브가 연결되지 않았습니다.")
    ext = src["파일명"].rsplit(".", 1)[-1] if "." in src["파일명"] else ""
    out = {"copied": [], "errors": []}
    for t in targets:
        if t == number:
            out["errors"].append(f"{t}: 같은 거래입니다."); continue
        try:
            _, folder, name = _evid_folder_and_name(t, src["증빙종류"] or "", ext)
            up = drive.copy(src["드라이브파일ID"], folder, name)
            items = store.evidence_add([{"거래번호": t, "증빙종류": src["증빙종류"], "파일명": name, "원본파일명": "", "드라이브파일ID": up["id"],
                                         "크기": up["size"] or src.get("크기") or "", "업로드일": dt.date.today().isoformat(),
                                         "비고": f"복사: {src['증빙번호']}" + (f" · {src['비고']}" if src.get("비고") else "")}], folder["url"])
            if not name.startswith(drive.safe_part(items[0]["증빙번호"], 40) + "_"):  # 그 사이 다른 증빙이 번호를 가져감
                sync_evidence_names(t)
                name = next((e["파일명"] for e in store.evidence_for(t) if e["증빙번호"] == items[0]["증빙번호"]), name)
            out["copied"].append({"거래번호": t, "증빙번호": items[0]["증빙번호"], "파일명": name})
        except HTTPException as e:
            out["errors"].append(f"{t}: {e.detail}")
        except Exception as e:
            out["errors"].append(f"{t}: {e}")
    return out


@app.post("/api/evidence/sync-all")
def evidence_sync_all():
    """모든 증빙을 드라이브와 맞춘다: 이름 변경 반영, 지운(휴지통) 파일의 증빙 행 삭제, 번호 재부여로 어긋난 폴더 이름 수정.
    → {numbers, renamed, removed: [증빙번호…], folders_fixed, errors: [..]}"""
    st = drive.status()
    if not (st.get("connected") or st.get("mock")):
        raise HTTPException(400, "구글 드라이브가 연결되지 않았습니다.")
    if drive.moving():
        raise HTTPException(400, "드라이브를 다른 계정으로 옮기는 중입니다. 이전이 끝난 뒤 다시 시도하세요.")
    out = {"numbers": 0, "renamed": 0, "removed": [], "folders_fixed": 0, "errors": []}
    for number in store.evidence_numbers_with_files():
        out["numbers"] += 1
        try:
            res = store.evidence_sync(number, drive.file_meta)
        except Exception as e:
            out["errors"].append(f"{number}: {e}"); continue
        out["renamed"] += res["renamed"]; out["removed"] += res["removed"]
        try:  # 번호 재부여로 증빙번호가 바뀐 파일의 이름 (이름 맨 앞이 증빙번호)
            out["renamed"] += sync_evidence_names(number)
        except Exception as e:
            out["errors"].append(f"{number} 이름: {e}")
        seen_folders = set()
        for it in res["items"]:  # 남은 파일의 부모 폴더 이름이 현재 번호와 다르면 수정 (한 폴더는 한 번만)
            fid = it.get("드라이브파일ID")
            if not fid or fid.startswith("mock:"):
                continue
            try:
                meta = drive.file_meta(fid) or {}
                for pid in meta.get("parents") or []:
                    if pid in seen_folders:
                        continue
                    seen_folders.add(pid)
                    if drive.fix_folder_name(pid, number):
                        out["folders_fixed"] += 1
            except Exception as e:
                out["errors"].append(f"{number} 폴더: {e}")
    return out


@app.post("/api/evidence/{number}/entry")
def evidence_entry(number: str, body: dict):
    """파일 없이 증빙 항목(실물만)을 만든다. body: {증빙종류, 비고}. 증빙번호를 부여하고 드라이브는 건드리지 않음."""
    kind = body.get("증빙종류") if body.get("증빙종류") is not None else body.get("kind")
    note = body.get("비고") if body.get("비고") is not None else body.get("note")
    return store.evidence_entry(number, str(kind or ""), str(note or ""))


@app.post("/api/evidence/{number}")
async def evidence_upload(number: str, files: list[UploadFile] = File(...), kind: str = Form(""),
                          date: str = Form(""), note: str = Form(""), row: str = Form(""),
                          evno: str = Form("", alias="증빙번호"), replace: str = Form("")):
    """여러 파일을 드라이브에 올리고 증빙 시트에 기록. 집행(거래번호)은 SecondCare/장부연도/연구비/과제코드/거래번호,
    적립금(적립번호)은 SecondCare/장부연도/적립금/거래처코드/적립번호 (사용자 결정 2026-11-30).
    row(증빙 시트 행) 또는 증빙번호를 주면 그 '실물만' 항목에 파일 1개를 첨부한다 (증빙번호·증빙종류·비고 유지, 이미 파일이 있으면 409)."""
    subj = store.evidence_subject(number)
    if subj is None:
        raise HTTPException(404, "집행 또는 적립금 행을 찾을 수 없습니다.")
    rec, is_dep = subj["rec"], subj["kind"] == "deposit"
    # 파일명 재료: 증빙번호·거래처·금액, 날짜는 집행의 원인발생일·적립금의 일자 (적요는 파일명에 넣지 않음)
    base_date = rec["일자"] if is_dep else rec["원인발생일"]
    target = None
    if row.strip() or evno.strip():
        if row.strip() and not row.strip().isdigit():
            raise HTTPException(400, "row 는 숫자여야 합니다.")
        target = next((e for e in store.evidence_for(number)
                       if (not row.strip() or e["_row"] == int(row)) and (not evno.strip() or e["증빙번호"] == evno.strip())), None)
        if target is None:
            raise HTTPException(404, "첨부할 증빙 항목을 찾을 수 없습니다. 새로고침 후 다시 시도하세요.")
        do_replace = store._yes(replace)
        if target["has_file"] and not do_replace:
            raise HTTPException(409, f"증빙 {target['증빙번호']} 에는 이미 파일이 있습니다. 새 파일은 [업로드]로 따로 올리거나 [교체]를 쓰세요.")
        if do_replace and not target["has_file"]:
            do_replace = False  # 파일이 없으면 그냥 첨부
        if len(files) != 1:
            raise HTTPException(400, "증빙 항목 하나에는 파일 1개만 첨부할 수 있습니다.")
        kind = target["증빙종류"] or kind
    if not kind.strip():
        raise HTTPException(400, "증빙종류를 입력하세요.")
    d = store._to_date(date) or base_date or dt.date.today().isoformat()
    if not store._valid_date(d):
        raise HTTPException(400, "날짜 형식이 올바르지 않습니다 (YYYY-MM-DD).")
    yymmdd = d[2:4] + d[5:7] + d[8:10]
    blobs = []
    for f in files:  # 크기 검사를 먼저 전부 수행 (중간 실패로 고아 파일이 생기지 않도록)
        data = await f.read()
        if len(data) > 25 * 1024 * 1024:
            raise HTTPException(413, f"{f.filename}: 25MB 를 넘습니다. 아무것도 올리지 않았습니다.")
        if not data:
            raise HTTPException(400, f"{f.filename}: 빈 파일입니다.")
        blobs.append((f, data))
    folder = drive.ensure_folder(_evid_parts(number, rec, is_dep))
    existing = store.evidence_names(number)
    evnos = [target["증빙번호"]] if target is not None else store.evidence_next_numbers(number, len(blobs))
    if target is not None and do_replace:  # 교체: 같은 이름을 다시 쓸 수 있게 (확장자가 다르면 새 이름)
        existing = [x for x in existing if x != target["파일명"]]
    items, uploaded = [], []
    try:
        for (f, data), evno in zip(blobs, evnos):
            ext = (f.filename or "").rsplit(".", 1)[-1] if "." in (f.filename or "") else ""
            name = drive.build_filename(evno, rec["거래처"], kind, rec["금액"], yymmdd, ext, existing)
            existing.append(name)
            up = drive.upload(folder, name, data, f.content_type or "")
            uploaded.append(up["id"])
            items.append({"거래번호": number, "증빙종류": kind.strip(), "파일명": name, "원본파일명": "",  # 원본 이름은 남기지 않음 (2026-10-20 사용자 결정)
                          "드라이브파일ID": up["id"], "크기": up["size"], "업로드일": dt.date.today().isoformat(), "비고": note})
        if target is not None:  # 실물만 항목에 첨부(또는 교체): 파일 열만 채움 (증빙번호·종류·비고 유지)
            saved = [store.evidence_attach(target["_row"], {c: items[0][c] for c in store.EVID_FILE_COLS},
                                           {"거래번호": number, "증빙번호": target["증빙번호"]}, folder["url"], replace=bool(target is not None and do_replace))]
        else:
            saved = store.evidence_add(items, folder["url"])
    except Exception:
        for fid in uploaded:  # 이번 요청에서 올린 파일은 되돌림(휴지통)
            try:
                drive.trash(fid)
            except Exception:
                pass
        raise
    if target is not None and do_replace and target.get("드라이브파일ID") and target["드라이브파일ID"] != saved[0]["드라이브파일ID"]:
        try:  # 장부가 새 파일을 가리킨 뒤 옛 파일은 휴지통으로 (실패해도 교체는 완료)
            drive.trash(target["드라이브파일ID"])
        except Exception:
            pass
    if [it["증빙번호"] for it in saved] != evnos:  # 그 사이 다른 증빙이 번호를 가져감: 부여된 번호로 이름을 다시 만든다
        try:
            sync_evidence_names(number)
            names = {e["증빙번호"]: e["파일명"] for e in store.evidence_for(number)}
            for it in saved:
                it["파일명"] = names.get(it["증빙번호"], it["파일명"])
        except Exception:
            pass
    for it in saved:
        it["url"] = drive.file_url(it["드라이브파일ID"])
        it["has_file"] = True
    return {"items": saved, "folder": folder, "attached": target is not None, "replaced": bool(target is not None and do_replace)}


@app.delete("/api/evidence/{row}")
def evidence_delete(row: int, body: dict | None = None):
    rec = store.evidence_delete(row, (body or {}).get("expect"))
    try:
        drive.trash(rec.get("드라이브파일ID") or "")
    except drive.DriveError as e:
        return {"ok": True, "warning": f"장부에서는 지웠지만 드라이브 휴지통 이동 실패: {e}"}
    return {"ok": True}


def _kind(kind: str):
    if kind not in store._SHEETS:
        raise HTTPException(404, "unknown kind")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _pause():
    """콘솔(run.bat)에서는 창이 바로 닫히지 않게 기다린다. 서버(도커·systemd)에는 stdin 이 없다."""
    if sys.stdin and sys.stdin.isatty():
        input("아무 키나 누르면 종료합니다...")


if __name__ == "__main__":
    if not store.DATA_PATH.exists():
        print(f"[오류] 장부 파일을 찾을 수 없습니다: {store.DATA_PATH}\n"
              "  → 파일을 app 폴더의 상위 폴더에 두거나 .env 의 LEDGER_XLSX 에 경로를 지정하세요.")
        _pause()
        raise SystemExit(1)
    try:
        _names = store.sheet_names()
        missing = [s for s in (store.SHEET_BUDGET, store.SHEET_EXEC, store.SHEET_REQ) if s not in _names]
        if missing:
            print(f"[오류] 장부에 필수 시트가 없습니다: {', '.join(missing)}\n  → 센터 지출장부 양식 파일인지 확인하세요.")
            _pause()
            raise SystemExit(1)
    except SystemExit:
        raise
    except Exception as e:
        print(f"[오류] 장부 파일을 열 수 없습니다: {e}")
        _pause()
        raise SystemExit(1)
    try:
        before = set(_names)
        store.init_file()
        after = set(store.sheet_names())
        added = sorted(after - before)
        if added:
            print(f"[안내] 장부 구조를 보정했습니다: 시트 추가 {added}. 보정 전 파일은 app/backup 에 백업됨.")
    except store.LedgerLocked as e:
        print(f"[경고] {e} (구조 보정은 첫 저장 시 적용됩니다)")
    ai_state = f"사용 ({ai.provider()} / {ai.model()})" if ai.enabled() else "비활성 (우하단 설정에서 API 키 입력)"
    if auth.bypass_email():
        login_state = f"우회 (LEDGER_AUTH_BYPASS={auth.bypass_email()}; 검사용, 운영에서는 끄세요)"
    elif not auth.allowed_emails():
        login_state = "[경고] LEDGER_ALLOWED_EMAILS 가 비어 있어 아무도 로그인할 수 없습니다 (README 2-1)"
    elif not auth.client_path().exists():
        login_state = f"[경고] OAuth 클라이언트 파일이 없습니다: {auth.client_path().name} (README 2-1)"
    else:
        login_state = f"구글 로그인, 허용 {len(auth.allowed_emails())}명, 리다이렉트 {auth.redirect_uri()}"
    print(f"장부 파일: {store.DATA_PATH}\nAI: {ai_state}\n로그인: {login_state}\n브라우저: http://{HOST}:{PORT}  (종료: Ctrl+C)")
    import socket
    with socket.socket() as _s:
        if _s.connect_ex((HOST, PORT)) == 0:
            print(f"[안내] 이미 실행 중입니다: http://{HOST}:{PORT} (이 창은 닫아도 됩니다)")
            raise SystemExit(0)
    print("※ 이 콘솔 창을 닫으면 앱이 종료됩니다.")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
