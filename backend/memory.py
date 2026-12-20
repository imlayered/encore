"""Long-term memory: short per-user facts added to every chat and task."""
import time

from . import db

MAX_MEMORIES = 200
MAX_LEN = 500

db.SCHEMA += """
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  content TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_user ON memories(user_id, id);
"""


def list_for(user_id: int):
    return db.all("SELECT id, content, created FROM memories WHERE user_id=? ORDER BY id", user_id)


def add(user_id: int, content: str) -> int:
    content = " ".join(content.split())[:MAX_LEN]
    if not content:
        raise ValueError("Memory is empty")
    if db.one("SELECT COUNT(*) n FROM memories WHERE user_id=?", user_id)["n"] >= MAX_MEMORIES:
        raise ValueError(f"Memory is full ({MAX_MEMORIES} items). Delete some in Settings → Memory.")
    dup = db.one("SELECT id FROM memories WHERE user_id=? AND lower(content)=lower(?)", user_id, content)
    if dup:
        return dup["id"]
    return db.run("INSERT INTO memories(user_id, content, created) VALUES(?,?,?)", user_id, content, time.time())


def delete(user_id: int, mem_id: int):
    row = db.one("SELECT content FROM memories WHERE id=? AND user_id=?", mem_id, user_id)
    if row:
        db.run("DELETE FROM memories WHERE id=? AND user_id=?", mem_id, user_id)
    return row["content"] if row else None


def prompt_block(memories: list, auto: bool = True) -> str:
    s = ("\n\nLong-term memory: you can remember things about the user across conversations. "
         "When the user shares lasting information about themselves — where they live, their name, job, family, "
         "preferences, ongoing projects — or explicitly asks you to remember something, call save_memory with one "
         "short, self-contained fact written in third person (e.g. \"Lives in Ashburn, Virginia\"). Don't save "
         "temporary or trivial details, things already saved, or sensitive data (passwords, health, finances) unless "
         "they ask. If a saved fact becomes outdated, delete_memory the old one and save the new one. If they ask you "
         "to forget something, call delete_memory. Use what you remember naturally (e.g. their city for weather or "
         "local questions) without announcing that you remembered it. After saving, at most acknowledge it briefly and "
         "naturally (the app already shows a \"Memory updated\" note).")
    if auto:
        s += ("\n\nYou also save memories on your own initiative: when something in the conversation will clearly be "
              "useful later — a stated preference, a correction, a recurring topic, a decision or constraint, how they "
              "like answers formatted — call save_memory for it without being asked, as long as it's lasting and not "
              "sensitive. Don't save one-off details or anything you're unsure about.")
    if memories:
        s += "\nWhat you currently remember about the user:\n" + "\n".join(f"[{m['id']}] {m['content']}" for m in memories)
    else:
        s += "\nYou don't remember anything about the user yet."
    return s
