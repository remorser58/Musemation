"""Shared 2api completion outbox. Never hold a job transaction while calling OMP."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys


class ConversationMemory:
    def __init__(self, owner, bot=None):
        self.owner = owner
        self.bot = bot
        override = os.environ.get('OMATION_MEMORY_WRITER')
        default = Path.home() / '.local/bin/omation-memory'
        self.writer = override if override is not None else str(default) if default.is_file() else None
        if self.writer == 'off':
            self.writer = None
        if self.writer and not os.path.isabs(self.writer):
            print('mneMopi disabled: set OMATION_MEMORY_WRITER to an absolute path or off.', file=sys.stderr)
            self.writer = None
        self.cwd = os.path.abspath(os.environ.get('OMATION_MEMORY_CWD') or
                                   getattr(getattr(owner, 'workspace', None), 'root', None) or os.getcwd())

    def stage(self, db, uid, key, prompt, session=None):
        if not self.writer or (self.bot and re.fullmatch(r'bothub-[0-9a-f-]{36}', key)):
            return
        from chat import INTRO
        if prompt.startswith(INTRO):
            try:
                turns = json.loads(prompt[len(INTRO):])
                if turns[-1]['role'] != 'user' or not isinstance(turns[-1]['content'], str):
                    return
                prompt = turns[-1]['content']
            except (ValueError, TypeError, KeyError, IndexError, RecursionError):
                return
        db.execute('''CREATE TABLE IF NOT EXISTS omation_turns(
                       job TEXT PRIMARY KEY, cwd TEXT NOT NULL, question TEXT NOT NULL, session TEXT)''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS omation_discard AFTER UPDATE OF state ON jobs
                       WHEN NEW.state NOT IN ('queued','offered','sending','running','completed')
                       BEGIN DELETE FROM omation_turns WHERE job=NEW.id; END''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS omation_cleanup AFTER DELETE ON jobs
                       BEGIN DELETE FROM omation_turns WHERE job=OLD.id; END''')
        db.execute('INSERT INTO omation_turns VALUES(?,?,?,?)', (uid, self.cwd, prompt, session))

    def flush(self):
        if not self.writer:
            return
        try:
            with self.owner.tx(read_only=True) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omation_turns'").fetchone():
                    return
                rows = db.execute('''SELECT j.id,j.model,t.cwd,t.question,j.output,t.session,j.account
                                     FROM omation_turns t JOIN jobs j ON j.id=t.job
                                     WHERE j.state='completed' ORDER BY j.ended_at,t.rowid''').fetchall()
            for uid, model, cwd, question, output, session, account in rows:
                item = dict(bot=self.bot or model, id=uid, user=question, assistant=output,
                            session=session or account or 'default', cwd=cwd)
                wire = json.dumps(item, ensure_ascii=False).encode('utf-8')
                for key in self.owner.path.parent.glob('*.key'):
                    if not key.is_symlink() and key.is_file() and key.stat().st_size <= 512:
                        secret = key.read_bytes().strip()
                        if len(secret) >= 24:
                            wire = wire.replace(secret, b'[REDACTED]')
                subprocess.run([self.writer], input=wire, timeout=10, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with self.owner.tx() as db:
                    db.execute('DELETE FROM omation_turns WHERE job=?', (uid,))
        except (OSError, sqlite3.Error, subprocess.SubprocessError, UnicodeError) as exc:
            print('mneMopi pending (' + type(exc).__name__ + '). Check omation-memory and restart to replay.',
                  file=sys.stderr)
