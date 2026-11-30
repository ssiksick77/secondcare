"""드라이브 계정 이전 (2026-11-30): 옛 계정의 증빙·신청 첨부를 새 계정의 새 폴더 구조로 다시 올리고 장부의 파일 연결을 바꾼다.

순서: 설정에서 새 계정 동의(drive.finish_connect → 상태 ready) → start() → 토큰 교체(drive.move_begin, 상태 running)
→ 장부 연도마다 파일을 내려받아 올림(옛 ID → 새 파일 기록은 drive_move.json 에 남아, 다시 시도하면 이어서 한다)
→ 한 연도의 파일이 모두 옮겨지면 그 장부의 파일 ID 를 한 번에 바꿈(store.files_remap) → 전부 끝나면 done.
오류가 남으면 error 로 멈춘다: 장부는 옮겨진 연도만 바뀌어 있고, [다시 시도] 또는 [취소](옛 계정으로 복귀, 바뀐 장부가 없을 때만)를 고른다.
옛 계정의 파일은 지우지 않는다. 옛 계정에서 이미 지워진 파일은 건너뛴다(그 증빙 행은 평소처럼 다음 조회 때 장부에서 빠진다)."""
from __future__ import annotations

import logging
import re
import threading

import db
import drive
import store

log = logging.getLogger("drive_move")
_thread: threading.Thread | None = None
_YYMMDD_RE = re.compile(r"_(\d{6})(?:_\d{1,2})?(?:\.[^.]*)?$")  # 끝의 _n 은 같은 이름 번호 (6자리 금액을 날짜로 읽지 않게 두 자리까지)


def alive() -> bool:
    return bool(_thread and _thread.is_alive())


def status() -> dict:
    st = drive.status()
    if st.get("move"):
        st["move"]["alive"] = alive()
    return st


def _years() -> list[str]:
    """파일이 붙은 행이 있는 장부 연도 (지금 보는 연도 먼저)."""
    cur = store.ledger_year()
    if not store.USE_DB:
        return [cur]
    out = []
    for y in store.ledger_years():
        with db.session(db.year_path(y)) as con:
            n = 0
            for t in ("evidence", "ratt"):
                try:
                    n += con.execute(f'SELECT COUNT(*) FROM "{t}" WHERE COALESCE("드라이브파일ID", \'\') <> \'\'').fetchone()[0]
                except Exception:  # 옛 스키마의 장부
                    pass
        if n or y == cur:
            out.append(y)
    return sorted(out, key=lambda y: y != cur)


def _jobs() -> list[dict]:
    """지금 보는 장부에서 옮길 파일: {old, parts(새 폴더), name(새 이름)}. 새 계정의 파일(이미 바뀐 행)은 뺀다."""
    data = store.read_all()
    year = store.ledger_year()
    done_ids = {m["id"] for m in drive.move_map().values()}
    execs = {r["거래번호"]: r for r in data["exec"] if r.get("거래번호")}
    deps = {r[store.DEP_NO]: r for r in data["deposit"] if r.get(store.DEP_NO)}
    jobs, taken = [], {}
    for e in data["evidence"]:
        fid, number = str(e.get("드라이브파일ID") or "").strip(), str(e.get("거래번호") or "").strip()
        if not fid or fid.startswith("mock:") or fid in done_ids:
            continue
        rec, is_dep = (deps[number], True) if number in deps else (execs.get(number) or {}, False)
        cur = str(e.get("파일명") or "")
        base = str((rec.get("일자") if is_dep else rec.get("원인발생일")) or "")
        m = _YYMMDD_RE.search(cur)
        yymmdd = m[1] if m else (base[2:4] + base[5:7] + base[8:10] if len(base) >= 10 else "000000")
        names = taken.setdefault(number, [])
        name = drive.build_filename(e.get("증빙번호") or number, rec.get("거래처") or "", e.get("증빙종류") or "", rec.get("금액") or 0,
                                    yymmdd, cur.rsplit(".", 1)[-1] if "." in cur else "", names)
        names.append(name)
        parts = drive.deposit_parts(year, number) if is_dep else drive.exec_parts(year, rec.get("재원") or "미분류", number)
        jobs.append({"old": fid, "parts": parts, "name": name, "label": e.get("증빙번호") or number})
    for a in data.get("ratt") or []:
        fid, number = str(a.get("드라이브파일ID") or "").strip(), str(a.get("신청번호") or "").strip()
        if not fid or fid.startswith("mock:") or fid in done_ids:
            continue
        jobs.append({"old": fid, "parts": drive.request_parts(year, number), "name": a.get("파일명") or fid, "label": number})
    return jobs


def _move_ledger(errors: list[str], gone: list[str], count: dict) -> bool:
    """지금 보는 장부의 파일을 옮기고, 오류가 없으면 장부의 파일 ID 를 바꾼다. 바꿨으면(또는 바꿀 것이 없으면) True."""
    ok = True
    for j in _jobs():
        mp = drive.move_map()
        if j["old"] not in mp:
            try:
                got = drive.fetch_old(j["old"])
                if got is None:
                    gone.append(j["label"])
                    count["done"] += 1
                    drive.move_progress(done=count["done"], gone=gone)
                    continue
                folder = drive.ensure_folder(j["parts"])
                up = drive.upload(folder, j["name"], got[0], got[1])
                mp[j["old"]] = {"id": up["id"], "name": j["name"], "folder": folder["url"]}
            except Exception as e:
                ok = False
                errors.append(f"{j['label']}: {str(e)[:160]}")
                drive.move_progress(errors=errors[-20:])
                continue
        count["done"] += 1
        drive.move_progress(map=mp, done=count["done"])
    if ok:
        n = store.files_remap(drive.move_map())
        if n["evidence"] or n["ratt"]:
            drive.move_progress(remapped=True)
    return ok


def _run():
    errors, gone, count = [], [], {"done": 0}
    origin = store.ledger_year()
    try:
        with drive.mover():
            if drive.move_state() == "ready":
                drive.move_begin()
            drive.move_progress(state="running", errors=[], gone=[], done=0)
            years = _years()
            total = 0
            for y in years:
                if y != store.ledger_year():
                    store.set_year(y)
                total += len(_jobs())
            drive.move_progress(total=total)
            for y in years:
                if y != store.ledger_year():
                    store.set_year(y)
                _move_ledger(errors, gone, count)
    except Exception as e:  # 토큰 교체 실패 등
        log.exception("드라이브 이전 실패")
        errors.append(str(e)[:200])
    finally:
        try:
            if store.USE_DB and store.ledger_year() != origin:
                store.set_year(origin)
        except Exception:
            log.exception("장부 연도 복귀 실패")
    if drive.move_state() == "running":
        drive.move_progress(state="error" if errors else "done", errors=errors[-20:], gone=gone)


def start() -> dict:
    global _thread
    if alive():
        raise drive.DriveError("이전이 이미 진행 중입니다.")
    st = drive.move_state()
    if st not in ("ready", "running", "error"):  # running 인데 스레드가 없다 = 서버가 중간에 다시 시작됨: 이어서 한다
        raise drive.DriveError("이전할 새 계정이 준비되지 않았습니다. 설정에서 '다른 계정으로 이전'을 먼저 누르세요.")
    author = store.current_author()

    def work():
        store.set_author(author)
        _run()
    _thread = threading.Thread(target=work, name="drive-move", daemon=True)
    _thread.start()
    return status()


def cancel() -> dict:
    if alive():
        raise drive.DriveError("이전이 진행 중입니다. 끝난 뒤(또는 오류로 멈춘 뒤) 취소하세요.")
    drive.move_cancel()
    return status()


def dismiss() -> dict:
    """끝난 이전의 안내를 지운다 (옛 계정 토큰은 남긴다)."""
    if drive.move_state() == "done":
        drive._rm(drive.MOVE_LOG)
    return status()
