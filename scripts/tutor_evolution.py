#!/usr/bin/env python3
"""JSON-only CLI for course onboarding, term memory, and consented Skill evolution."""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import uuid

APP_DIR = Path.home() / ".zero_basic_question_tutor"
DEFAULT_CONFIG = APP_DIR / "mysql.json"
DEFAULT_BACKUPS = APP_DIR / "backups"


def config_path() -> Path:
    return Path(os.environ.get("ZBQT_CONFIG", str(DEFAULT_CONFIG))).expanduser()


def backup_dir() -> Path:
    return Path(os.environ.get("ZBQT_BACKUP_DIR", str(DEFAULT_BACKUPS))).expanduser()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def atomic_write(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def load_config() -> dict:
    path = config_path()
    if not path.exists():
        raise RuntimeError(f"MySQL 尚未配置，请先运行 init；配置文件：{path}")
    config = json.loads(path.read_text(encoding="utf-8"))
    config["host"] = os.environ.get("ZBQT_MYSQL_HOST", config["host"])
    config["port"] = int(os.environ.get("ZBQT_MYSQL_PORT", config["port"]))
    config["user"] = os.environ.get("ZBQT_MYSQL_USER", config["user"])
    config["password"] = os.environ.get("ZBQT_MYSQL_PASSWORD", config.get("password", ""))
    config["database"] = os.environ.get("ZBQT_MYSQL_DATABASE", config["database"])
    return config


def connect(use_database: bool = True, config: dict | None = None):
    cfg = config or load_config()
    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError("缺少 PyMySQL，请运行：python -m pip install -r scripts/requirements.txt") from exc
    return pymysql.connect(
        host=cfg["host"], port=int(cfg["port"]), user=cfg["user"], password=cfg["password"],
        database=cfg["database"] if use_database else None, charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor, autocommit=False,
    )


def ensure_schema(conn) -> None:
    statements = [
        """CREATE TABLE IF NOT EXISTS tutor_profile (
            id TINYINT PRIMARY KEY, course_name VARCHAR(128) NOT NULL,
            learner_level VARCHAR(128) NOT NULL DEFAULT '零基础',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS term_state (
            course_name VARCHAR(128) NOT NULL, term VARCHAR(255) NOT NULL,
            explained BOOLEAN NOT NULL DEFAULT FALSE, explanation TEXT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            PRIMARY KEY (course_name, term)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS evolution_proposals (
            proposal_id CHAR(36) PRIMARY KEY, summary TEXT NOT NULL,
            skill_path TEXT NOT NULL, base_sha256 CHAR(64) NOT NULL,
            candidate_content LONGTEXT NOT NULL, diff_content LONGTEXT NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            decided_at TIMESTAMP NULL, applied_at TIMESTAMP NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS skill_changes (
            change_id CHAR(36) PRIMARY KEY, proposal_id CHAR(36) NOT NULL,
            operation VARCHAR(16) NOT NULL, backup_path TEXT NOT NULL,
            source_backup_path TEXT NULL, before_sha256 CHAR(64) NOT NULL,
            after_sha256 CHAR(64) NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_proposal_created (proposal_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    ]
    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)
    conn.commit()


def get_course(cur, requested: str | None = None) -> str:
    if requested:
        return requested
    cur.execute("SELECT course_name FROM tutor_profile WHERE id=1")
    row = cur.fetchone()
    if not row:
        raise RuntimeError("尚未设置课程，请先运行 init")
    return row["course_name"]


def command_init(args) -> dict:
    course = args.course or input("这是什么课？例如：操作系统：").strip()
    level = args.learner_level or input("学生基础？默认零基础：").strip() or "零基础"
    host = args.host or input("MySQL 主机 [127.0.0.1]：").strip() or "127.0.0.1"
    port = args.port or int(input("MySQL 端口 [3306]：").strip() or "3306")
    database = args.database or input("数据库名 [zero_basic_tutor]：").strip() or "zero_basic_tutor"
    user = args.user or input("MySQL 用户名 [root]：").strip() or "root"
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise ValueError("数据库名只能包含字母、数字和下划线")
    password = os.environ.get("ZBQT_MYSQL_PASSWORD") or getpass.getpass("MySQL 密码（输入时不显示）：")
    cfg = {"host": host, "port": port, "database": database, "user": user, "password": password}
    conn = connect(False, cfg)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.commit()
    finally:
        conn.close()
    config_path().parent.mkdir(parents=True, exist_ok=True)
    atomic_write(config_path(), json.dumps(cfg, ensure_ascii=False, indent=2))
    try:
        os.chmod(config_path(), 0o600)
    except OSError:
        pass
    conn = connect(True, cfg)
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tutor_profile(id,course_name,learner_level) VALUES(1,%s,%s) "
                "ON DUPLICATE KEY UPDATE course_name=VALUES(course_name),learner_level=VALUES(learner_level)",
                (course, level),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "initialized": True, "course": course, "learner_level": level,
            "database": database, "config": str(config_path()),
            "notice": "连接信息仅保存在本机用户目录，不写入 Skill 或 GitHub"}


def command_status(_args) -> dict:
    if not config_path().exists():
        return {"ok": True, "initialized": False, "needs": ["course", "mysql"],
                "message": "首次使用需要询问课程并配置 MySQL"}
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT course_name,learner_level FROM tutor_profile WHERE id=1")
            row = cur.fetchone()
        return {"ok": True, "initialized": bool(row), "profile": row,
                "needs": [] if row else ["course"]}
    finally:
        conn.close()


def bool_term_explained(term: str, course: str | None = None) -> dict:
    """Boolean-style term check returned as a JSON-serializable object."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            course_name = get_course(cur, course)
            cur.execute("SELECT explained,explanation,updated_at FROM term_state WHERE course_name=%s AND term=%s",
                        (course_name, term))
            row = cur.fetchone()
        return {"ok": True, "course": course_name, "term": term,
                "found": row is not None, "explained": bool(row and row["explained"]),
                "explanation": row.get("explanation") if row else None}
    finally:
        conn.close()


def command_record_term(args) -> dict:
    conn = connect()
    try:
        with conn.cursor() as cur:
            course = get_course(cur, args.course)
            cur.execute(
                "INSERT INTO term_state(course_name,term,explained,explanation) VALUES(%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE explained=VALUES(explained),explanation=VALUES(explanation)",
                (course, args.term, args.explained, args.explanation),
            )
        conn.commit()
        return {"ok": True, "course": course, "term": args.term, "explained": args.explained}
    finally:
        conn.close()


def command_propose(args) -> dict:
    skill_path = str(Path(args.skill).resolve())
    base = read_text(skill_path)
    candidate = read_text(args.candidate)
    diff = "".join(difflib.unified_diff(base.splitlines(True), candidate.splitlines(True),
                                        fromfile="SKILL.md（当前）", tofile="SKILL.md（候选）"))
    if not diff:
        raise ValueError("候选稿与当前 Skill 完全相同，无需进化")
    proposal_id = str(uuid.uuid4())
    base_hash = sha256_text(base)
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO evolution_proposals(proposal_id,summary,skill_path,base_sha256,candidate_content,diff_content) "
                "VALUES(%s,%s,%s,%s,%s,%s)",
                (proposal_id, args.summary, skill_path, base_hash, candidate, diff),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "proposal_id": proposal_id, "status": "pending", "summary": args.summary,
            "base_sha256": base_hash, "diff": diff,
            "message": "请先向用户展示差异；只有明确同意后才能 apply"}


def get_proposal(cur, proposal_id: str, lock: bool = False) -> dict:
    sql = "SELECT * FROM evolution_proposals WHERE proposal_id=%s" + (" FOR UPDATE" if lock else "")
    cur.execute(sql, (proposal_id,))
    row = cur.fetchone()
    if not row:
        raise ValueError("提案不存在")
    return row


def command_show(args) -> dict:
    conn = connect()
    try:
        with conn.cursor() as cur:
            row = get_proposal(cur, args.proposal_id)
        return {"ok": True, "proposal_id": args.proposal_id, "summary": row["summary"],
                "status": row["status"], "base_sha256": row["base_sha256"], "diff": row["diff_content"]}
    finally:
        conn.close()


def command_reject(args) -> dict:
    conn = connect()
    try:
        with conn.cursor() as cur:
            row = get_proposal(cur, args.proposal_id, True)
            if row["status"] != "pending":
                raise ValueError(f"只有 pending 提案可以拒绝，当前状态：{row['status']}")
            cur.execute("UPDATE evolution_proposals SET status='rejected',decided_at=NOW() WHERE proposal_id=%s",
                        (args.proposal_id,))
        conn.commit()
        return {"ok": True, "proposal_id": args.proposal_id, "status": "rejected"}
    finally:
        conn.close()


def command_apply(args) -> dict:
    if args.confirm != "APPLY":
        raise ValueError("必须在用户看过差异并明确同意后，传入 --confirm APPLY")
    conn = connect()
    wrote = False
    backup = None
    try:
        with conn.cursor() as cur:
            row = get_proposal(cur, args.proposal_id, True)
            if row["status"] != "pending":
                raise ValueError(f"只有 pending 提案可以应用，当前状态：{row['status']}")
            target = Path(row["skill_path"])
            current = read_text(target)
            if sha256_text(current) != row["base_sha256"]:
                raise ValueError("Skill 在提案后已变化，停止覆盖；请基于最新版本重新生成提案")
            backup_dir().mkdir(parents=True, exist_ok=True)
            backup = backup_dir() / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.proposal_id}-before.md"
            backup.write_bytes(target.read_bytes())
            change_id = str(uuid.uuid4())
            after_hash = sha256_text(row["candidate_content"])
            cur.execute(
                "INSERT INTO skill_changes(change_id,proposal_id,operation,backup_path,before_sha256,after_sha256) "
                "VALUES(%s,%s,'APPLY',%s,%s,%s)",
                (change_id, args.proposal_id, str(backup), row["base_sha256"], after_hash),
            )
            atomic_write(target, row["candidate_content"])
            wrote = True
            cur.execute("UPDATE evolution_proposals SET status='applied',decided_at=NOW(),applied_at=NOW() WHERE proposal_id=%s",
                        (args.proposal_id,))
        conn.commit()
        return {"ok": True, "proposal_id": args.proposal_id, "change_id": change_id,
                "status": "applied", "backup": str(backup), "after_sha256": after_hash}
    except Exception:
        conn.rollback()
        if wrote and backup:
            shutil.copy2(backup, row["skill_path"])
        raise
    finally:
        conn.close()


def command_rollback(args) -> dict:
    if args.confirm != "ROLLBACK":
        raise ValueError("必须在用户明确同意回滚后，传入 --confirm ROLLBACK")
    conn = connect()
    wrote = False
    safety_backup = None
    try:
        with conn.cursor() as cur:
            proposal = get_proposal(cur, args.proposal_id, True)
            if proposal["status"] != "applied":
                raise ValueError("只有最新状态为 applied 的提案可以回滚")
            cur.execute("SELECT * FROM skill_changes WHERE proposal_id=%s AND operation='APPLY' "
                        "ORDER BY created_at DESC LIMIT 1 FOR UPDATE", (args.proposal_id,))
            change = cur.fetchone()
            if not change:
                raise ValueError("找不到可回滚的应用记录")
            target = Path(proposal["skill_path"])
            current = read_text(target)
            if sha256_text(current) != change["after_sha256"]:
                raise ValueError("当前文件在该版本之后又有修改；请先回滚更新的版本")
            original_bytes = Path(change["backup_path"]).read_bytes()
            original = original_bytes.decode("utf-8")
            backup_dir().mkdir(parents=True, exist_ok=True)
            safety_backup = backup_dir() / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.proposal_id}-before-rollback.md"
            safety_backup.write_bytes(target.read_bytes())
            rollback_id = str(uuid.uuid4())
            restored_hash = sha256_text(original)
            cur.execute(
                "INSERT INTO skill_changes(change_id,proposal_id,operation,backup_path,source_backup_path,before_sha256,after_sha256) "
                "VALUES(%s,%s,'ROLLBACK',%s,%s,%s,%s)",
                (rollback_id, args.proposal_id, str(safety_backup), change["backup_path"],
                 change["after_sha256"], restored_hash),
            )
            atomic_write(target, original)
            wrote = True
            cur.execute("UPDATE evolution_proposals SET status='rolled_back',decided_at=NOW() WHERE proposal_id=%s",
                        (args.proposal_id,))
        conn.commit()
        return {"ok": True, "proposal_id": args.proposal_id, "rollback_id": rollback_id,
                "status": "rolled_back", "restored_sha256": restored_hash,
                "safety_backup": str(safety_backup)}
    except Exception:
        conn.rollback()
        if wrote and safety_backup:
            shutil.copy2(safety_backup, proposal["skill_path"])
        raise
    finally:
        conn.close()


def command_history(args) -> dict:
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT p.proposal_id,p.summary,p.status,p.created_at,c.change_id,c.operation,"
                        "c.before_sha256,c.after_sha256,c.backup_path,c.created_at AS changed_at "
                        "FROM evolution_proposals p LEFT JOIN skill_changes c ON p.proposal_id=c.proposal_id "
                        "ORDER BY p.created_at DESC,c.created_at DESC LIMIT %s", (args.limit,))
            rows = cur.fetchall()
        return {"ok": True, "history": rows}
    finally:
        conn.close()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="首次询问课程和 MySQL 连接信息并自动建表")
    init.add_argument("--course"); init.add_argument("--learner-level")
    init.add_argument("--host"); init.add_argument("--port", type=int)
    init.add_argument("--database"); init.add_argument("--user")
    init.set_defaults(func=command_init)
    status = sub.add_parser("status", help="返回首次配置状态 JSON"); status.set_defaults(func=command_status)
    check = sub.add_parser("check-term", help="以 JSON 返回术语是否已解释")
    check.add_argument("--term", required=True); check.add_argument("--course")
    check.set_defaults(func=lambda args: bool_term_explained(args.term, args.course))
    record = sub.add_parser("record-term", help="记录或重置术语解释状态")
    record.add_argument("--term", required=True); record.add_argument("--course")
    record.add_argument("--explanation", default="")
    record.add_argument("--explained", type=lambda x: x.lower() == "true", choices=[True, False], default=True)
    record.set_defaults(func=command_record_term)
    propose = sub.add_parser("propose", help="保存候选稿和差异，不修改 Skill")
    propose.add_argument("--summary", required=True); propose.add_argument("--skill", required=True)
    propose.add_argument("--candidate", required=True); propose.set_defaults(func=command_propose)
    show = sub.add_parser("show", help="查看提案差异"); show.add_argument("--proposal-id", required=True)
    show.set_defaults(func=command_show)
    reject = sub.add_parser("reject", help="拒绝待处理提案"); reject.add_argument("--proposal-id", required=True)
    reject.set_defaults(func=command_reject)
    apply_p = sub.add_parser("apply", help="用户同意后备份并应用提案")
    apply_p.add_argument("--proposal-id", required=True); apply_p.add_argument("--confirm", required=True)
    apply_p.set_defaults(func=command_apply)
    rollback = sub.add_parser("rollback", help="用户同意后回滚最新已应用提案")
    rollback.add_argument("--proposal-id", required=True); rollback.add_argument("--confirm", required=True)
    rollback.set_defaults(func=command_rollback)
    history = sub.add_parser("history", help="查看进化与回滚历史")
    history.add_argument("--limit", type=int, default=20); history.set_defaults(func=command_history)
    return p


def main() -> int:
    args = parser().parse_args()
    try:
        result = args.func(args)
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
