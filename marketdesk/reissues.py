"""未认领咨询的补领：线索保管、两方独立核对与代次控制。"""

import hmac

from . import audit, consultations, identity
from .contracts import fields, forbidden, identifier, missing, refuse, stale

REISSUE_TTL = 86_400
PENDING_STATES = ("awaiting_booth", "awaiting_review")
TERMINAL_STATES = ("issued", "superseded", "withdrawn", "expired")
CLUE_MIN, CLUE_MAX = 8, 128
CLUE_DOMAIN = b"marketdesk/reissue-clue/v1/"


def clue_text(value):
    if not isinstance(value, str):
        refuse("clue", "核对线索须为本人独立保管的文本")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        refuse("clue", "核对线索含有无效字符")
    if not CLUE_MIN <= size <= CLUE_MAX or any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
        refuse("clue", f"核对线索须为 {CLUE_MIN} 至 {CLUE_MAX} 字节且不含控制字符")
    return value


def clue_hash(key, consultation, value):
    """只保留核对所需的键控摘要，原文不落库、不回显。"""
    msg = CLUE_DOMAIN + consultation.encode("ascii") + b"\0" + value.encode("utf-8")
    return hmac.digest(key, msg, "sha256").hex()


def redact_body(key, consultation, body):
    """通用请求指纹前将线索原文替换为键控摘要，避免线索进入请求留痕。"""
    if not isinstance(body, dict) or "clue" not in body:
        return body
    safe = dict(body)
    safe["clue"] = clue_hash(key, consultation, clue_text(safe["clue"]))
    return safe


def load(db, code):
    row = db.execute("SELECT * FROM reissues WHERE code=?", (identifier(code, "补领编号"),)).fetchone()
    if row is None:
        missing()
    return row


def sweep(db, now):
    """把已超时的等待补领转为终态，超时不触碰仍有效的原卡。"""
    rows = db.execute(
        "SELECT * FROM reissues WHERE state IN (?,?) AND expires<=? ORDER BY code",
        (*PENDING_STATES, now),
    ).fetchall()
    for row in rows:
        db.execute(
            "UPDATE reissues SET state='expired',ended=?,reason='timed_out' WHERE code=?",
            (now, row["code"]),
        )
        audit.log(db, now, "system", "reissue_expired", row["code"], offices=(row["booth"],),
                  detail={"consultation": row["consultation"], "generation": row["card_generation"]})
    return [row["code"] for row in rows]


def void_pending(db, now, consultation, reason, *, extra_offices=()):
    """让同一咨询仍在等待的补领失效（撤回、改卡、撤回咨询或原卡先认领）。"""
    rows = db.execute(
        "SELECT * FROM reissues WHERE consultation=? AND state IN (?,?) ORDER BY code",
        (consultation, *PENDING_STATES),
    ).fetchall()
    for row in rows:
        db.execute(
            "UPDATE reissues SET state='superseded',ended=?,reason=? WHERE code=?",
            (now, reason, row["code"]),
        )
        audit.log(db, now, "system", "reissue_superseded", row["code"], offices=(row["booth"], *extra_offices),
                  detail={"consultation": consultation, "reason": reason, "generation": row["card_generation"]})
    return [row["code"] for row in rows]


def projection(row, now):
    info = {
        "reissue": row["code"], "consultation": row["consultation"], "state": row["state"],
        "generation": row["card_generation"], "created": row["created"], "expires": row["expires"],
    }
    if row["state"] in PENDING_STATES and now >= row["expires"]:
        info["state"] = "expired"
    if row["state"] == "issued":
        info.update(issued_at=row["issued_at"], collected_at=row["collected_at"])
    elif row["state"] == "withdrawn":
        info.update(ended=row["ended"], reason=row["reason"])
    elif row["state"] in {"superseded", "expired"}:
        info.update(ended=row["ended"], reason=row["reason"])
    return info


def request_reissue(db, who, now, data, key):
    fields(data, ("reissue", "consultation", "clue"))
    if who.role != "resident":
        forbidden()
    identity.require_fresh(db, who, now)
    sweep(db, now)
    code = identifier(data["reissue"], "补领编号")
    cid = identifier(data["consultation"], "咨询编号")
    row = consultations.load(db, cid)
    if (row["state"] != "open" or row["card_hash"] is None
            or not row["card_issued"] <= now < row["card_until"]):
        missing()
    wanted = clue_hash(key, cid, clue_text(data["clue"]))
    if not row["clue_hash"] or not hmac.compare_digest(row["clue_hash"], wanted):
        stale("clue_mismatch", "核对线索与出卡时独立保管的线索不一致")
    if db.execute("SELECT 1 FROM reissues WHERE code=?", (code,)).fetchone():
        stale("reissue_exists", "补领编号已使用")
    open_row = db.execute(
        "SELECT 1 FROM reissues WHERE consultation=? AND applicant=? AND state IN (?,?)",
        (cid, who.code, *PENDING_STATES),
    ).fetchone()
    if open_row:
        stale("reissue_already_open", "同一咨询已有本人在办的补领申请")
    area = identity.office(db, row["booth"])["area"]
    expires = min(now + REISSUE_TTL, row["card_until"])
    db.execute(
        """INSERT INTO reissues(code,consultation,applicant,booth,area,card_generation,
               replaced_card_hash,state,created,expires)
           VALUES(?,?,?,?,?,?,?, 'awaiting_booth', ?,?)""",
        (code, cid, who.code, row["booth"], area, row["card_generation"], row["card_hash"], now, expires),
    )
    audit.log(db, now, who.code, "reissue_requested", code, offices=(row["booth"],),
              detail={"consultation": cid, "generation": row["card_generation"]})
    return projection(load(db, code), now)


def stall_facts(db, row, now):
    consult = consultations.load(db, row["consultation"])
    return {
        "reissue": row["code"], "consultation": row["consultation"], "topic": consult["topic"],
        "topic_revision": consult["topic_revision"], "generation": row["card_generation"],
        "state": "expired" if row["state"] in PENDING_STATES and now >= row["expires"] else row["state"],
        "created": row["created"], "expires": row["expires"],
    }


def confirm_booth(db, who, now, data):
    fields(data, ("reissue",))
    sweep(db, now)
    row = load(db, data["reissue"])
    if who.role != "stall" or who.office != row["booth"]:
        forbidden()
    identity.require_fresh(db, who, now)
    consult = consultations.load(db, row["consultation"])
    if consult["state"] != "open" or consult["card_generation"] != row["card_generation"]:
        stale("reissue_generation", "原咨询卡片代次已变化，本补领申请不再适用")
    if row["state"] != "awaiting_booth":
        stale("reissue_stage", "该补领申请已不在原摊位核对环节")
    if now >= row["expires"]:
        stale("reissue_expired", "补领申请已超时")
    db.execute(
        "UPDATE reissues SET state='awaiting_review',booth_checked_at=?,booth_checker=? WHERE code=?",
        (now, who.code, row["code"]),
    )
    audit.log(db, now, who.code, "reissue_booth_confirmed", row["code"], offices=(row["booth"],),
              detail={"consultation": row["consultation"], "generation": row["card_generation"]})
    return stall_facts(db, load(db, row["code"]), now) | {"stage": "awaiting_review"}


def review_facts(db, row, now):
    consult = consultations.load(db, row["consultation"])
    return {
        "reissue": row["code"], "consultation": row["consultation"], "topic": consult["topic"],
        "generation": row["card_generation"], "booth": row["booth"],
        "booth_checked_at": row["booth_checked_at"],
        "state": "expired" if row["state"] in PENDING_STATES and now >= row["expires"] else row["state"],
        "created": row["created"], "expires": row["expires"],
    }


def confirm_review(db, who, now, data, key):
    fields(data, ("reissue",))
    sweep(db, now)
    row = load(db, data["reissue"])
    if who.role != "stall":
        forbidden()
    own = identity.office(db, who.office)
    if own["area"] != row["area"] or who.office == row["booth"]:
        forbidden()
    identity.require_fresh(db, who, now)
    consult = consultations.load(db, row["consultation"])
    if consult["state"] != "open" or consult["card_generation"] != row["card_generation"]:
        stale("reissue_generation", "原咨询卡片代次已变化，本补领申请不再适用")
    if row["state"] != "awaiting_review":
        stale("reissue_stage", "该补领申请已不在跨机构复核环节")
    if now >= row["expires"]:
        stale("reissue_expired", "补领申请已超时")
    generation = consult["card_generation"] + 1
    new_card = consultations.card_for(key, consult["code"], generation)
    replaced_hash = consult["card_hash"]
    db.execute(
        """UPDATE consultations SET card_hash=?,card_until=?,card_issued=?,card_generation=?
           WHERE code=?""",
        (identity.hash_token(new_card), now + consultations.CARD_LIFETIME, now, generation, consult["code"]),
    )
    db.execute(
        """UPDATE reissues SET state='issued',reviewed_at=?,reviewer=?,review_office=?,
               issued_at=?,replaced_card_hash=? WHERE code=?""",
        (now, who.code, who.office, now, replaced_hash, row["code"]),
    )
    others = db.execute(
        "SELECT code FROM reissues WHERE consultation=? AND state IN (?,?) AND code!=? ORDER BY code",
        (consult["code"], *PENDING_STATES, row["code"]),
    ).fetchall()
    for other in others:
        db.execute(
            "UPDATE reissues SET state='superseded',ended=?,reason='other_reissue_issued' WHERE code=?",
            (now, other["code"]),
        )
        audit.log(db, now, "system", "reissue_superseded", other["code"], offices=(row["booth"], who.office),
                  detail={"consultation": consult["code"], "reason": "other_reissue_issued",
                          "generation": row["card_generation"]})
    audit.log(db, now, who.code, "reissue_issued", row["code"], offices=(row["booth"], who.office),
              detail={"consultation": consult["code"], "generation": generation})
    return review_facts(db, load(db, row["code"]), now) | {"stage": "issued"}


def collect(db, who, now, data, key):
    fields(data, ("reissue",))
    if who.role != "resident":
        forbidden()
    identity.require_fresh(db, who, now)
    row = load(db, data["reissue"])
    if row["applicant"] != who.code:
        forbidden()
    if row["state"] != "issued":
        stale("reissue_stage", "只有已出卡且待本人认领的补领可领取")
    consult = consultations.load(db, row["consultation"])
    if consult["state"] != "open" or consult["card_generation"] != row["card_generation"] + 1:
        stale("reissue_generation", "补发卡片代次已不适用")
    if row["collected_at"] is None:
        db.execute("UPDATE reissues SET collected_at=? WHERE code=?", (now, row["code"]))
        audit.log(db, now, who.code, "reissue_collected", row["code"], offices=(row["booth"],),
                  detail={"consultation": row["consultation"], "generation": consult["card_generation"]})
        row = load(db, row["code"])
    return {
        "consultation": consult["code"], "reissue": row["code"], "generation": consult["card_generation"],
        "claim_card": consultations.card_for(key, consult["code"], consult["card_generation"]),
        "topic": consult["topic"], "card_until": consult["card_until"],
    }


def withdraw(db, who, now, data):
    fields(data, ("reissue",))
    sweep(db, now)
    if who.role != "resident":
        forbidden()
    identity.require_fresh(db, who, now)
    row = load(db, data["reissue"])
    if row["applicant"] != who.code:
        forbidden()
    if row["state"] not in PENDING_STATES:
        stale("reissue_stage", "只有等待中的补领申请可撤回")
    db.execute(
        "UPDATE reissues SET state='withdrawn',ended=?,reason='applicant_withdrew' WHERE code=?",
        (now, row["code"]),
    )
    audit.log(db, now, who.code, "reissue_withdrawn", row["code"], offices=(row["booth"],),
              detail={"consultation": row["consultation"], "generation": row["card_generation"]})
    return projection(load(db, row["code"]), now)


def resident_view(db, who, now, data):
    fields(data, ("reissue",))
    sweep(db, now)
    row = load(db, data["reissue"])
    if who.role != "resident" or row["applicant"] != who.code:
        missing()
    return projection(row, now)


def resident_list(db, who, now, data):
    fields(data, optional=("after", "limit", "state"))
    if who.role != "resident":
        forbidden()
    sweep(db, now)
    from .contracts import integer
    after = identifier(data["after"], "游标") if "after" in data else ""
    size = integer(data.get("limit", 25), "页长", low=1, high=80)
    clause, args = "", [who.code, after]
    if "state" in data:
        mark = identifier(data["state"], "补领状态")
        if mark not in PENDING_STATES + TERMINAL_STATES:
            stale("reissue_state", "补领状态超出允许范围")
        clause, args = "AND state=?", [who.code, after, mark]
    rows = db.execute(
        f"SELECT * FROM reissues WHERE applicant=? AND code>? {clause} ORDER BY code LIMIT ?",
        (*args, size + 1),
    ).fetchall()
    items = [projection(row, now) for row in rows[:size]]
    return {"items": items, "next_after": rows[size - 1]["code"] if len(rows) > size else None}


def booth_queue(db, who, now, data):
    fields(data, optional=("after", "limit", "state"))
    if who.role != "stall":
        forbidden()
    sweep(db, now)
    from .contracts import integer
    after = identifier(data["after"], "游标") if "after" in data else ""
    size = integer(data.get("limit", 25), "页长", low=1, high=80)
    clause, args = "", [who.office, after]
    if "state" in data:
        mark = identifier(data["state"], "补领状态")
        if mark not in PENDING_STATES + TERMINAL_STATES:
            stale("reissue_state", "补领状态超出允许范围")
        clause, args = "AND state=?", [who.office, after, mark]
    rows = db.execute(
        f"SELECT * FROM reissues WHERE booth=? AND code>? {clause} ORDER BY code LIMIT ?",
        (*args, size + 1),
    ).fetchall()
    items = [stall_facts(db, row, now) for row in rows[:size]]
    return {"items": items, "next_after": rows[size - 1]["code"] if len(rows) > size else None}


def review_queue(db, who, now, data):
    fields(data, optional=("after", "limit", "state"))
    if who.role != "stall":
        forbidden()
    own = identity.office(db, who.office)
    sweep(db, now)
    from .contracts import integer
    after = identifier(data["after"], "游标") if "after" in data else ""
    size = integer(data.get("limit", 25), "页长", low=1, high=80)
    args = [own["area"], who.office, after]
    clause = ""
    if "state" in data:
        mark = identifier(data["state"], "补领状态")
        if mark not in PENDING_STATES + TERMINAL_STATES:
            stale("reissue_state", "补领状态超出允许范围")
        clause = "AND r.state=?"
        args.append(mark)
    rows = db.execute(
        f"""SELECT r.* FROM reissues r JOIN offices o ON o.code=r.booth
            WHERE r.area=? AND r.booth!=? AND r.code>? {clause} ORDER BY r.code LIMIT ?""",
        (*args, size + 1),
    ).fetchall()
    items = [review_facts(db, row, now) for row in rows[:size]]
    return {"items": items, "next_after": rows[size - 1]["code"] if len(rows) > size else None}
