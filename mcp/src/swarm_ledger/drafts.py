from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, cast

from .db import write_tx
from .host import LedgerHost
from .identity import LedgerError, require_role, resolve

if TYPE_CHECKING:
    from .ledger import Ledger

DRAFT_READ_BUDGET = 20_000


def _lines(content: str) -> list[str]:
    lines = content.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def draft_applied(repo_root: Path, draft: dict) -> bool:
    return (
        _digest(repo_root / draft["path"])
        == hashlib.sha256(draft["content"].encode("utf-8")).hexdigest()
    )


class DraftsMixin(LedgerHost):
    def draft_save(self, caller: str, agent_id: str, path: str, content: str) -> dict:
        from .hooks import events

        ledger = cast("Ledger", self)
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "coder")
        row = self.conn.execute("SELECT * FROM agents WHERE agent_id = ?", (c.agent_id,))
        reason = events.write_refusal(ledger, dict(row.fetchone()), path)
        if reason is not None:
            raise LedgerError(reason)
        rel = str(events.repo_relative(ledger, path))
        target = self.repo_root / rel
        if target.exists() and not target.is_file():
            raise LedgerError(f"{rel} is not a file")
        count = len(_lines(content))
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "INSERT INTO drafts (run_id, agent_id, path, content, lines, base_sha256) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (c.run_id, c.agent_id, rel, content, count, _digest(target)),
            )
        return {"draft_id": cur.lastrowid, "path": rel, "lines": count}

    def _draft(self, run_id: int | None, draft_id: int) -> dict:
        row = self.conn.execute(
            "SELECT * FROM drafts WHERE draft_id = ? AND run_id = ?", (draft_id, run_id)
        ).fetchone()
        if row is None:
            raise LedgerError(f"no draft {draft_id} in this run")
        return dict(row)

    def draft_get(
        self,
        caller: str,
        agent_id: str,
        draft_id: int,
        from_line: int | None = None,
        to_line: int | None = None,
    ) -> dict:
        c = resolve(self.conn, caller, agent_id)
        draft = self._draft(c.run_id, draft_id)
        lines = _lines(draft["content"])
        start = 1 if from_line is None else from_line
        end = len(lines) if to_line is None else min(to_line, len(lines))
        if start < 1 or (to_line is not None and to_line < start) or start > max(len(lines), 1):
            raise LedgerError(
                f"from_line starts at 1, to_line is not before it, and draft {draft_id} has "
                f"{len(lines)} lines"
            )
        text: list[str] = []
        used = -1
        for line in lines[start - 1 : end]:
            used += len(line) + 1
            if text and used > DRAFT_READ_BUDGET:
                break
            text.append(line)
        last = start + len(text) - 1
        joined = "\n".join(text)
        result = {
            "draft_id": draft_id,
            "path": draft["path"],
            "lines": len(lines),
            "from_line": start,
            "to_line": last,
            "text": joined[:DRAFT_READ_BUDGET],
        }
        if len(joined) > DRAFT_READ_BUDGET:
            result["cut"] = True
        if last < end:
            result["next_from_line"] = last + 1
        return result

    def draft_text(self, run_id: int | None, agent_id: str, draft_id: int, rel: str | None) -> str:
        draft = self._draft(run_id, draft_id)
        if draft["agent_id"] != agent_id:
            raise LedgerError(
                f"draft {draft_id} belongs to another agent; only its writer writes it"
            )
        if draft["path"] != rel:
            raise LedgerError(f"draft {draft_id} is for {draft['path']}; Write that path")
        if _digest(self.repo_root / draft["path"]) != draft["base_sha256"]:
            raise LedgerError(
                f"{rel} changed since draft {draft_id} was saved; read it and save a new draft"
            )
        return draft["content"]
