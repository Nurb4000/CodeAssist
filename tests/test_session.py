"""Tests for session management."""
import pytest

from codeassist.session import Session, init_db


async def _count(db, table, column, value):
    cursor = await db.execute(
        f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?", (value,)
    )
    return (await cursor.fetchone())["n"]


@pytest.mark.asyncio
async def test_get_db_rolls_back_failed_operation():
    """A failed operation must not leave an open transaction / write lock for the
    next borrower of a pooled connection. SQLite reports a connection's own
    uncommitted writes, so without a rollback on error the failed insert would
    surface to the reused connection as stale rows (the _DBPool.release bug)."""
    from codeassist.session import get_db, init_db

    await init_db()
    async with get_db() as db:
        await db.execute("CREATE TABLE rolltest (id INTEGER)")
        await db.commit()

    # A failing write inside get_db() must leave the pooled connection clean.
    with pytest.raises(RuntimeError):
        async with get_db() as db:
            await db.execute("INSERT INTO rolltest (id) VALUES (99)")
            raise RuntimeError("boom")

    async with get_db() as db2:
        cursor = await db2.execute("SELECT COUNT(*) FROM rolltest WHERE id = 99")
        count = (await cursor.fetchone())[0]

    assert count == 0, "failed operation must be rolled back for the next borrower"


class TestSession:
    """Test session CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_session(self):
        """Test creating a new session."""
        await init_db()
        session = await Session.create()
        
        assert session.id is not None
        assert len(session.id) > 0

    @pytest.mark.asyncio
    async def test_create_session_uses_local_time_for_default_name(self, monkeypatch):
        """The placeholder timestamp is user-facing, so it must show local time."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from codeassist import timeutil

        eastern = ZoneInfo("America/New_York")
        monkeypatch.setattr(timeutil, "local_timezone", lambda: eastern)

        await init_db()
        session = await Session.create()
        sessions = await Session.list_all()
        row = next(s for s in sessions if s["id"] == session.id)
        created = datetime.fromisoformat(row["created_at"]).astimezone(eastern)
        assert row["name"] == created.strftime("%Y-%m-%d %H:%M")

    @pytest.mark.asyncio
    async def test_create_session_with_name(self):
        """Test creating a session with a custom name."""
        await init_db()
        session = await Session.create(name="Test Session")
        
        sessions = await Session.list_all()
        matching = [s for s in sessions if s["id"] == session.id]
        assert len(matching) == 1
        assert matching[0]["name"] == "Test Session"

    @pytest.mark.asyncio
    async def test_list_sessions(self):
        """Test listing all sessions."""
        await init_db()
        
        # Create multiple sessions
        await Session.create(name="Session 1")
        await Session.create(name="Session 2")
        
        sessions = await Session.list_all()
        assert len(sessions) == 2

    @pytest.mark.asyncio
    async def test_get_or_create_latest(self):
        """Test getting the latest session or creating one."""
        await init_db()
        
        # No sessions exist
        session = await Session.get_or_create_latest()
        assert session.id is not None
        
        # Create another session
        session2 = await Session.create(name="Newest")
        latest = await Session.get_or_create_latest()
        assert latest.id == session2.id

    @pytest.mark.asyncio
    async def test_add_message(self):
        """Test adding a message to a session."""
        await init_db()
        session = await Session.create()
        
        msg_id = await session.add_message("user", "Hello")
        assert msg_id is not None
        
        messages = await session.get_messages()
        assert len(messages) == 1
        assert messages[0]["role"] == "user"
        assert messages[0]["content"] == "Hello"

    @pytest.mark.asyncio
    async def test_delete_message(self):
        """Deleting one message removes it and leaves its neighbours alone."""
        await init_db()
        session = await Session.create()

        first = await session.add_message("user", "Hello")
        second = await session.add_message("assistant", "About to be discarded")
        await session.add_message("user", "Next question")

        deleted = await session.delete_message(second)
        assert deleted == 1

        messages = await session.get_messages()
        assert [m["id"] for m in messages] == [first, messages[-1]["id"]]
        assert all("discarded" not in (m["content"] or "") for m in messages)

    @pytest.mark.asyncio
    async def test_delete_message_is_scoped_to_the_session(self):
        """A message id from another session must not be deletable through this one."""
        await init_db()
        session = await Session.create()
        other = await Session.create()

        mine = await session.add_message("user", "Mine")
        theirs = await other.add_message("user", "Theirs")

        assert await session.delete_message(theirs) == 0
        assert [m["id"] for m in await session.get_messages()] == [mine]

    @pytest.mark.asyncio
    async def test_delete_message_clears_child_rows(self):
        """Attachments are cascaded in the schema, but the pool does not enable
        PRAGMA foreign_keys, so they have to go explicitly or they are orphaned."""
        await init_db()
        session = await Session.create()

        msg_id = await session.add_message(
            "user", "See attached", attachments=[{"name": "a.txt", "content": "hi"}]
        )
        await session.delete_message(msg_id)

        from codeassist.session import get_db

        async with get_db() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) AS n FROM message_attachments WHERE message_id = ?",
                (msg_id,),
            )
            row = await cursor.fetchone()
        assert row["n"] == 0

    @pytest.mark.asyncio
    async def test_delete_messages_after_cleans_referencing_questions(self):
        """Rolling back a turn must drop questions raised against the messages it
        removes. ``questions.message_id`` has no foreign key, so the cascade never
        fired and the question was orphaned by the rollback."""
        from codeassist.session import get_db

        await init_db()
        session = await Session.create()

        before = await session.add_message("user", "before")
        during = await session.add_message("assistant", "raised a question")

        # A question the assistant raised during the turn being rolled back.
        async with get_db() as db:
            await db.execute(
                "INSERT INTO questions (id, session_id, message_id, questions) "
                "VALUES (?, ?, ?, ?)",
                ("q-orphan", session.id, during, "Can you clarify?"),
            )

        deleted = await session.delete_messages_after(before)
        assert deleted >= 1, "precondition: the turn was actually rolled back"

        async with get_db() as db:
            assert await _count(db, "messages", "id", during) == 0
            assert await _count(db, "questions", "message_id", during) == 0

    @pytest.mark.asyncio
    async def test_undo_last_turn_removes_completed_turn(self):
        """A completed turn ends in an assistant text reply, so anchoring on the
        last assistant row and deleting strictly after it was a no-op."""
        await init_db()
        session = await Session.create()

        u1 = await session.add_message("user", "first")
        a1 = await session.add_message("assistant", "first answer")
        u2 = await session.add_message("user", "second")
        await session.add_message("assistant", "second answer")

        deleted = await session.undo_last_turn()

        assert deleted == 2
        assert [m["id"] for m in await session.get_messages()] == [u1, a1]
        assert u2 not in [m["id"] for m in await session.get_messages()]

    @pytest.mark.asyncio
    async def test_undo_last_turn_removes_tool_only_ending_atomically(self):
        """Deleting only the tool result used to leave the assistant tool_calls
        row with no following tool message, an invalid transcript."""
        await init_db()
        session = await Session.create()

        u1 = await session.add_message("user", "first")
        a1 = await session.add_message("assistant", "first answer")
        u2 = await session.add_message("user", "use a tool")
        await session.add_message(
            "assistant",
            None,
            tool_calls=[{
                "id": "call_1",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            }],
        )
        await session.add_message("tool", "tool output", tool_call_id="call_1")

        deleted = await session.undo_last_turn()

        assert deleted == 3
        assert [m["id"] for m in await session.get_messages()] == [u1, a1]

    @pytest.mark.asyncio
    async def test_undo_last_turn_handles_interrupted_assistant_call(self):
        """An assistant tool_calls row with no tool result was also stranded by
        the old strict-after deletion."""
        await init_db()
        session = await Session.create()

        u1 = await session.add_message("user", "first")
        a1 = await session.add_message("assistant", "first answer")
        await session.add_message("user", "interrupted")
        await session.add_message(
            "assistant",
            None,
            tool_calls=[{
                "id": "call_2",
                "type": "function",
                "function": {"name": "shell", "arguments": "{}"},
            }],
        )

        deleted = await session.undo_last_turn()

        assert deleted == 2
        assert [m["id"] for m in await session.get_messages()] == [u1, a1]

    @pytest.mark.asyncio
    async def test_delete_messages_after_ties_on_timestamp_use_rowid(self):
        """Same-timestamp rows must be ordered by insertion (rowid), not left
        behind by a strict created_at comparison (F3)."""
        from codeassist.session import get_db

        await init_db()
        session = await Session.create()

        before = await session.add_message("user", "before")
        after = await session.add_message("assistant", "same timestamp")
        async with get_db() as db:
            await db.execute(
                "UPDATE messages SET created_at = ? WHERE session_id = ?",
                ("2026-01-01T00:00:00+00:00", session.id),
            )
            await db.commit()

        deleted = await session.delete_messages_after(before)

        assert deleted == 1
        remaining = [m["id"] for m in await session.get_messages()]
        assert remaining == [before]
        assert after not in remaining

    @pytest.mark.asyncio
    async def test_add_multiple_messages(self):
        """Test adding multiple messages."""
        await init_db()
        session = await Session.create()
        
        await session.add_message("user", "Hello")
        await session.add_message("assistant", "Hi!")
        await session.add_message("user", "How are you?")
        
        messages = await session.get_messages()
        assert len(messages) == 3

    @pytest.mark.asyncio
    async def test_add_message_with_tool_calls(self):
        """Test adding a message with tool calls."""
        await init_db()
        session = await Session.create()
        
        tool_calls = [
            {
                "id": "call_123",
                "type": "function",
                "function": {
                    "name": "read",
                    "arguments": '{"file_path": "test.py"}'
                }
            }
        ]
        
        await session.add_message(
            "assistant",
            content="Let me read that file.",
            tool_calls=tool_calls
        )
        
        messages = await session.get_messages()
        assert len(messages) == 1
        assert messages[0]["tool_calls"] is not None

    @pytest.mark.asyncio
    async def test_add_message_with_tool_result(self):
        """Test adding a tool result message."""
        await init_db()
        session = await Session.create()
        
        await session.add_message(
            "tool",
            content="File contents here...",
            tool_call_id="call_123"
        )
        
        messages = await session.get_messages()
        assert len(messages) == 1
        assert messages[0]["role"] == "tool"
        assert messages[0]["tool_call_id"] == "call_123"

    @pytest.mark.asyncio
    async def test_rename_session(self):
        """Test renaming a session."""
        await init_db()
        session = await Session.create(name="Original Name")
        
        await session.rename("New Name")
        
        sessions = await Session.list_all()
        matching = [s for s in sessions if s["id"] == session.id]
        assert len(matching) == 1
        assert matching[0]["name"] == "New Name"

    @pytest.mark.asyncio
    async def test_delete_session(self):
        """Test deleting a session."""
        await init_db()
        session = await Session.create(name="To Delete")
        
        # Add some messages
        await session.add_message("user", "Test message")
        
        # Delete the session
        await session.delete()
        
        # Verify session is gone
        sessions = await Session.list_all()
        assert len(sessions) == 0
        
        # Verify messages are gone
        messages = await session.get_messages()
        assert len(messages) == 0

    @pytest.mark.asyncio
    async def test_delete_session_orphans_no_child_tables(self):
        """Session.delete must clear every session-owned table.

        The schema declares ON DELETE CASCADE on these tables, but the pool never
        enables PRAGMA foreign_keys, so the cascade never fires and rows were
        orphaned (tool_executions, llm_usage, session_summaries, session_tags,
        file_snapshots, questions, todos, subagent_tasks, session_exports). Insert
        one row into each and assert they are all gone after delete()."""
        from codeassist.session import get_db

        await init_db()
        session = await Session.create(name="To Delete")
        msg_id = await session.add_message("user", "hi")
        child = await Session.create(name="Subagent Child")

        async def _insert(table, rows):
            cols = ", ".join(rows[0].keys())
            placeholders = ", ".join("?" * len(rows[0]))
            for r in rows:
                await db.execute(
                    f"INSERT INTO {table} ({cols}) VALUES ({placeholders})",
                    list(r.values()),
                )

        async with get_db() as db:
            await _insert(
                "session_summaries",
                [{"id": "s1", "session_id": session.id, "summary": "sum"}],
            )
            await _insert(
                "tool_executions",
                [{"id": "t1", "session_id": session.id, "tool_name": "read"}],
            )
            await _insert(
                "llm_usage",
                [{"id": "u1", "session_id": session.id, "model": "gpt"}],
            )
            await _insert(
                "session_tags",
                [{"id": "g1", "session_id": session.id, "tag": "red"}],
            )
            await _insert(
                "file_snapshots",
                [
                    {
                        "id": "f1",
                        "session_id": session.id,
                        "file_path": "/tmp/a.txt",
                        "action": "write",
                    }
                ],
            )
            await _insert(
                "questions",
                [
                    {
                        "id": "q1",
                        "session_id": session.id,
                        "message_id": msg_id,
                        "questions": "what?",
                    }
                ],
            )
            await _insert(
                "todos",
                [{"id": "d1", "session_id": session.id, "content": "do a thing"}],
            )
            await _insert(
                "session_exports",
                [{"id": "x1", "session_id": session.id}],
            )
            await _insert(
                "subagent_tasks",
                [
                    {
                        "id": "p1",
                        "parent_session_id": session.id,
                        "child_session_id": child.id,
                        "description": "sidekick",
                        "subagent_type": "code",
                    }
                ],
            )

        await session.delete()

        async with get_db() as db:
            for table in (
                "session_summaries",
                "tool_executions",
                "llm_usage",
                "session_tags",
                "file_snapshots",
                "questions",
                "todos",
                "session_exports",
            ):
                cursor = await db.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE session_id = ?",
                    (session.id,),
                )
                assert (await cursor.fetchone())["n"] == 0

            # subagent_tasks is keyed by parent/child, so check both sides.
            parent_rows = await _count(db, "subagent_tasks", "parent_session_id", session.id)
            assert parent_rows == 0
            child_rows = await _count(db, "subagent_tasks", "child_session_id", child.id)
            assert child_rows == 0

    @pytest.mark.asyncio
    async def test_delete_session_clears_process_wide_trust(self):
        """Session.delete must clear the per-session trust flags from the
        process-wide dicts. They intentionally survive reconnects but must not
        survive deletion -- otherwise every created/deleted session leaks entries
        into SESSION_TRUST / SESSION_TOOL_TRUST until the server exhausts memory."""
        from codeassist.agent import SESSION_TOOL_TRUST, SESSION_TRUST

        await init_db()
        session = await Session.create(name="Trustee")

        SESSION_TRUST[session.id] = {"workspace": True, "shell": False}
        SESSION_TOOL_TRUST[session.id] = {"read", "write"}

        await session.delete()

        assert session.id not in SESSION_TRUST
        assert session.id not in SESSION_TOOL_TRUST

    @pytest.mark.asyncio
    async def test_fork_session(self):
        """Test forking a session."""
        await init_db()
        original = await Session.create(name="Original")
        
        # Add messages to original
        await original.add_message("user", "Question 1")
        await original.add_message("assistant", "Answer 1")
        await original.add_message("user", "Question 2")
        
        # Fork the session
        forked = await original.fork(name="Forked Session")
        
        # Verify fork has same messages
        original_messages = await original.get_messages()
        forked_messages = await forked.get_messages()
        
        assert len(forked_messages) == len(original_messages)
        assert forked.id != original.id

    @pytest.mark.asyncio
    async def test_session_updated_at(self):
        """Test that updated_at is set on message add."""
        await init_db()
        session = await Session.create(name="Test")
        
        # Get initial updated_at
        sessions = await Session.list_all()
        initial_updated = next(s for s in sessions if s["id"] == session.id)["updated_at"]
        
        # Add a message
        await session.add_message("user", "New message")
        
        # Check updated_at changed
        sessions = await Session.list_all()
        new_updated = next(s for s in sessions if s["id"] == session.id)["updated_at"]
        
        assert new_updated != initial_updated

    @pytest.mark.asyncio
    async def test_add_message_with_attachments(self):
        """Test adding a message with image attachments."""
        await init_db()
        session = await Session.create()

        attachments = [
            {
                "attachment_type": "image",
                "mime_type": "image/png",
                "file_name": "diagram.png",
                "data": "data:image/png;base64,iVBORw0KGgo=",
            }
        ]

        msg_id = await session.add_message("user", "Look at this", attachments=attachments)
        assert msg_id is not None

        messages = await session.get_messages()
        assert len(messages) == 1
        assert messages[0]["content"] == "Look at this"
        assert messages[0]["attachments"] == attachments

    @pytest.mark.asyncio
    async def test_fork_session_preserves_attachments(self):
        """Test that forking a session copies attachments."""
        await init_db()
        original = await Session.create(name="Original")

        attachments = [
            {
                "attachment_type": "image",
                "mime_type": "image/jpeg",
                "file_name": "shot.jpg",
                "data": "data:image/jpeg;base64,/9j/4AAQ",
            }
        ]
        await original.add_message("user", "Check this", attachments=attachments)

        forked = await original.fork(name="Forked")

        original_messages = await original.get_messages()
        forked_messages = await forked.get_messages()

        assert len(forked_messages) == len(original_messages)
        assert forked_messages[0]["attachments"] == original_messages[0]["attachments"]

    @pytest.mark.asyncio
    async def test_delete_session_removes_attachments(self):
        """Test that deleting a session cleans up attachments."""
        await init_db()
        session = await Session.create()

        await session.add_message(
            "user",
            "With image",
            attachments=[{
                "attachment_type": "image",
                "mime_type": "image/png",
                "file_name": "pic.png",
                "data": "data:image/png;base64,abc123",
            }],
        )

        await session.delete()

        sessions = await Session.list_all()
        assert len(sessions) == 0

        import sqlite3

        from codeassist.session import DB_PATH
        conn = sqlite3.connect(DB_PATH)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM message_attachments"
            ).fetchone()[0]
            assert count == 0
        finally:
            conn.close()


class TestAgentSelection:
    """Per-session agent selection persistence (review item I / agent switcher)."""

    @pytest.mark.asyncio
    async def test_set_and_get_agent_name_round_trip(self):
        await init_db()
        session = await Session.create(name="Agent Pick")
        assert await session.get_agent_name() is None

        await session.set_agent_name("research")
        assert await session.get_agent_name() == "research"

        await session.set_agent_name("default")
        assert await session.get_agent_name() == "default"

    @pytest.mark.asyncio
    async def test_agent_name_is_per_session(self):
        await init_db()
        s1 = await Session.create(name="One")
        s2 = await Session.create(name="Two")

        await s1.set_agent_name("default")
        assert await s1.get_agent_name() == "default"
        assert await s2.get_agent_name() is None


class TestAutoTitle:
    """Sessions with untouched timestamp names get auto-titled from the first user message."""

    @pytest.mark.asyncio
    async def test_first_user_message_replaces_default_title(self):
        from codeassist.session import is_default_title
        await init_db()
        s = await Session.create()
        sessions = await Session.list_all()
        original = next(s_ for s_ in sessions if s_["id"] == s.id)["name"]
        assert is_default_title(original)

        await s.add_message("user", "Fix the login timeout bug")
        sessions = await Session.list_all()
        title = next(s_ for s_ in sessions if s_["id"] == s.id)["name"]
        assert title == "Fix the login timeout bug"

    @pytest.mark.asyncio
    async def test_second_user_message_does_not_retitle(self):
        await init_db()
        s = await Session.create()
        await s.add_message("user", "Refactor auth module")
        await s.add_message("user", "Add test coverage")
        sessions = await Session.list_all()
        title = next(s_ for s_ in sessions if s_["id"] == s.id)["name"]
        assert title == "Refactor auth module"

    @pytest.mark.asyncio
    async def test_renamed_session_not_overwritten(self):
        await init_db()
        s = await Session.create(name="My Project")
        await s.add_message("user", "Help me build a CLI")
        sessions = await Session.list_all()
        title = next(s_ for s_ in sessions if s_["id"] == s.id)["name"]
        assert title == "My Project"

    @pytest.mark.asyncio
    async def test_long_title_truncated_at_word(self):
        from codeassist.session import derive_title
        long = "Investigate the strange race condition in the async worker pool" * 2
        title = derive_title(long)
        assert len(title) <= 62
        assert title.endswith('…')
        assert not title.endswith(' ')

    @pytest.mark.asyncio
    async def test_title_source_tracks_default_and_explicit_names(self):
        await init_db()
        auto = await Session.create()
        named = await Session.create(name="My Project")
        rows = {s["id"]: s for s in await Session.list_all()}
        assert rows[auto.id]["title_source"] == "default"
        assert rows[named.id]["title_source"] == "manual"

    @pytest.mark.asyncio
    async def test_manual_timestamp_like_name_is_not_auto_retitled(self):
        await init_db()
        s = await Session.create(name="2026-01-02 03:04")
        await s.add_message("user", "Refactor auth module")
        row = next(s_ for s_ in await Session.list_all() if s_["id"] == s.id)
        assert row["name"] == "2026-01-02 03:04"
        assert row["title_source"] == "manual"

    @pytest.mark.asyncio
    async def test_manual_rename_marks_title_source_manual(self):
        await init_db()
        s = await Session.create()
        await s.add_message("user", "Refactor auth module")
        await s.rename("Custom Name")
        row = next(s_ for s_ in await Session.list_all() if s_["id"] == s.id)
        assert row["name"] == "Custom Name"
        assert row["title_source"] == "manual"

    @pytest.mark.asyncio
    async def test_ai_title_replaces_heuristic_title_after_first_turn(self):
        await init_db()
        s = await Session.create()
        await s.add_message("user", "Fix the login timeout bug")
        await s.add_message("assistant", "I'll inspect the auth handler and its retry logic.")

        llm = _FakeTitleLLM('"Login timeout fix"')
        title = await s.maybe_generate_ai_title(llm)

        assert title == "Login timeout fix"
        row = next(s_ for s_ in await Session.list_all() if s_["id"] == s.id)
        assert row["name"] == "Login timeout fix"
        assert row["title_source"] == "ai"
        assert llm.calls
        # Reasoning models need room to think before producing the title.
        assert llm.max_tokens >= 512

    @pytest.mark.asyncio
    async def test_ai_title_does_not_overwrite_manual_name(self):
        await init_db()
        s = await Session.create(name="My Project")
        await s.add_message("user", "Help me build a CLI")
        await s.add_message("assistant", "Sure, let's start with the command parser.")

        llm = _FakeTitleLLM("CLI builder")
        assert await s.maybe_generate_ai_title(llm) is None
        row = next(s_ for s_ in await Session.list_all() if s_["id"] == s.id)
        assert row["name"] == "My Project"
        assert row["title_source"] == "manual"
        assert llm.calls == []

    @pytest.mark.asyncio
    async def test_ai_title_waits_for_a_reply(self):
        await init_db()
        s = await Session.create()
        await s.add_message("user", "First request")

        llm = _FakeTitleLLM("First request title")
        assert await s.maybe_generate_ai_title(llm) is None
        assert llm.calls == []

    @pytest.mark.asyncio
    async def test_ai_title_is_generated_once(self):
        await init_db()
        s = await Session.create()
        await s.add_message("user", "Fix login timeout")
        await s.add_message("assistant", "Looking at the auth retry path.")

        first = _FakeTitleLLM("Login timeout fix")
        assert await s.maybe_generate_ai_title(first) == "Login timeout fix"

        second = _FakeTitleLLM("A different title")
        assert await s.maybe_generate_ai_title(second) is None
        assert second.calls == []
        row = next(s_ for s_ in await Session.list_all() if s_["id"] == s.id)
        assert row["name"] == "Login timeout fix"

    def test_normalize_ai_title_strips_model_decoration(self):
        from codeassist.session import normalize_ai_title
        assert normalize_ai_title('Title: "Fix auth bug."') == "Fix auth bug"
        assert normalize_ai_title("```\n**Fix auth bug**\n```") == "Fix auth bug"
        assert normalize_ai_title("1. Session title: Fix auth bug") == "Fix auth bug"
        assert normalize_ai_title("   \n  ") is None


class _FakeTitleLLM:
    def __init__(self, response: str):
        self.response = response
        self.calls = []
        self.max_tokens = None
        self.temperature = None

    async def stream(self, messages, *, max_tokens=None, temperature=None):
        from codeassist.llm import TextDelta
        self.calls.append(messages)
        self.max_tokens = max_tokens
        self.temperature = temperature
        yield TextDelta(content=self.response)


class TestPinning:
    """Pin/unpin sessions and pinned-first ordering."""

    @pytest.mark.asyncio
    async def test_set_pinned(self):
        await init_db()
        s = await Session.create(name="Pin me")
        await Session.set_pinned(s.id, True)
        sessions = await Session.list_all()
        row = next(s_ for s_ in sessions if s_["id"] == s.id)
        assert row["is_pinned"] == 1

    @pytest.mark.asyncio
    async def test_pinned_sessions_sort_first(self):
        import asyncio
        await init_db()
        s1 = await Session.create(name="First")
        await asyncio.sleep(0.05)
        s2 = await Session.create(name="Second")
        await Session.set_pinned(s2.id, True)
        sessions = await Session.list_all()
        ids = [s_["id"] for s_ in sessions]
        assert ids.index(s2.id) < ids.index(s1.id)

    @pytest.mark.asyncio
    async def test_list_all_includes_summary_field(self):
        await init_db()
        s = await Session.create(name="Summary test")
        sessions = await Session.list_all()
        row = next(s_ for s_ in sessions if s_["id"] == s.id)
        assert "summary" in row
        assert row["summary"] is None

    @pytest.mark.asyncio
    async def test_update_message_persists_reasoning(self):
        """reasoning_content round-trips through update_message/get_messages so a
        reasoning-only turn survives reloads (schema v10)."""
        await init_db()
        s = await Session.create(name="Reasoning")
        msg_id = await s.add_message("assistant", content="")
        await s.update_message(
            msg_id,
            content=None,
            reasoning_content="Let me think through this step by step.",
        )
        msgs = await s.get_messages()
        assistant = next(m for m in msgs if m["id"] == msg_id)
        assert assistant["reasoning_content"] == "Let me think through this step by step."

    @pytest.mark.asyncio
    async def test_update_message_reasoning_none_leaves_column_null(self):
        """Updating content without reasoning must not clobber an existing
        reasoning block (partial update semantics)."""
        await init_db()
        s = await Session.create(name="Reasoning2")
        msg_id = await s.add_message("assistant", content="")
        await s.update_message(msg_id, reasoning_content="thinking")
        await s.update_message(msg_id, content="the answer")
        msgs = await s.get_messages()
        assistant = next(m for m in msgs if m["id"] == msg_id)
        assert assistant["content"] == "the answer"
        assert assistant["reasoning_content"] == "thinking"

    @pytest.mark.asyncio
    async def test_update_message_does_not_reorder_by_created_at(self):
        """Editing a non-final message must not move it to the end of the
        transcript. get_messages() orders by created_at, so created_at is an
        immutable creation timestamp; update_message() used to rewrite it on every
        edit, which re-sorted the edited row past all later messages."""
        await init_db()
        s = await Session.create(name="Ordering")

        a_id = await s.add_message("user", content="first")
        b_id = await s.add_message("assistant", content="second")
        c_id = await s.add_message("user", content="third")

        # Give each message a distinct, ordered created_at so the ordering is
        # deterministic regardless of clock resolution.
        from codeassist.session import get_db

        async with get_db() as db:
            for mid, ts in [(a_id, "2026-01-01T00:00:01"), (b_id, "2026-01-01T00:00:02"), (c_id, "2026-01-01T00:00:03")]:
                await db.execute(
                    "UPDATE messages SET created_at = ? WHERE id = ?", (ts, mid)
                )
            await db.commit()

        # Edit the *earliest* message's content.
        await s.update_message(a_id, content="first (edited)")

        msgs = await s.get_messages()
        order = [m["content"] for m in msgs]
        assert order == ["first (edited)", "second", "third"], (
            f"edit re-sorted the transcript: {order}"
        )
        # created_at must be unchanged by the edit.
        a_after = next(m for m in msgs if m["id"] == a_id)
        assert a_after["created_at"] == "2026-01-01T00:00:01"

    @pytest.mark.asyncio
    async def test_update_message_still_advances_session_updated_at(self):
        """The session's updated_at must still advance on an edit even though the
        message created_at is left immutable."""
        await init_db()
        s = await Session.create(name="UpdatedAt")
        msg_id = await s.add_message("assistant", content="x")

        from codeassist.session import get_db

        async with get_db() as db:
            cursor = await db.execute("SELECT updated_at FROM sessions WHERE id = ?", (s.id,))
            before = (await cursor.fetchone())[0]

        await s.update_message(msg_id, content="y")

        async with get_db() as db:
            cursor = await db.execute("SELECT updated_at FROM sessions WHERE id = ?", (s.id,))
            after = (await cursor.fetchone())[0]

        assert after != before, "session updated_at should advance on an edit"

    @pytest.mark.asyncio
    async def test_schema_v9_to_v10_migration_adds_reasoning_column(self):
        """Upgrading an existing v9 database adds the nullable reasoning_content
        column to messages and bumps schema_info to v10 (no data loss)."""
        await init_db()
        # Seed a pre-existing assistant message (as a v9 deploy would have).
        s = await Session.create(name="Legacy")
        legacy_id = await s.add_message("assistant", content="old answer without reasoning")

        # Simulate a v9 database by downgrading the recorded schema version.
        from codeassist import session as smod

        async with smod.get_db() as db:
            await db.execute(
                "INSERT OR REPLACE INTO schema_info (key, value) VALUES ('version', '9')"
            )
            await db.commit()

        # Re-run init_db -> migrates 9 all the way to the current schema version.
        await init_db()

        async with smod.get_db() as db:
            cur = await db.execute("PRAGMA table_info(messages)")
            cols = [r[1] for r in await cur.fetchall()]
            vcur = await db.execute(
                "SELECT value FROM schema_info WHERE key = 'version'"
            )
            version = (await vcur.fetchone())[0]

        # v10 adds reasoning_content; the DB advances past it (and v11-v13) to the
        # current schema version with no data loss.
        assert version == str(smod.SCHEMA_VERSION)
        assert "reasoning_content" in cols

        # v11 adds agents.steps and v12 adds agents.key (built-in budget overrides).
        async with smod.get_db() as adb:
            cur = await adb.execute("PRAGMA table_info(agents)")
            agent_cols = [r[1] for r in await cur.fetchall()]
            assert "steps" in agent_cols
            assert "key" in agent_cols

        # v13 adds the per-session plan table, so an old database gains it on
        # upgrade rather than failing every plan write afterwards.
        async with smod.get_db() as pdb:
            cur = await pdb.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='plan_tasks'"
            )
            assert await cur.fetchone(), "plan_tasks table should exist after migration"

        # The pre-existing message is preserved (column is nullable, not dropped).
        msgs = await s.get_messages()
        legacy = next(m for m in msgs if m["id"] == legacy_id)
        assert legacy["content"] == "old answer without reasoning"
        assert legacy["reasoning_content"] is None

    @pytest.mark.asyncio
    async def test_schema_v14_to_v15_migration_backfills_title_source(self):
        """Upgrading a pre-v15 database classifies existing session names so
        manually named sessions hide their generated summary, while timestamp
        and heuristic titles stay eligible for retitling."""
        await init_db()
        # No messages: the name stays the timestamp placeholder.
        default_s = await Session.create()
        auto_s = await Session.create()
        await auto_s.add_message("user", "Investigate the login timeout bug")
        manual_s = await Session.create(name="My Project")
        await manual_s.add_message("user", "Help me build a CLI")
        empty_manual_s = await Session.create(name="Empty notes")

        from codeassist import session as smod

        # Simulate a v14 database: no title_source column at all, so the
        # migration takes the ALTER TABLE path and backfills every row.
        async with smod.get_db() as db:
            await db.execute("ALTER TABLE sessions DROP COLUMN title_source")
            await db.execute(
                "INSERT OR REPLACE INTO schema_info (key, value) VALUES ('version', '14')"
            )
            await db.commit()

        await init_db()

        rows = {s["id"]: s for s in await Session.list_all()}
        assert rows[default_s.id]["title_source"] == "default"
        assert rows[auto_s.id]["title_source"] == "auto"
        assert rows[manual_s.id]["title_source"] == "manual"
        assert rows[empty_manual_s.id]["title_source"] == "manual"

        async with smod.get_db() as db:
            cur = await db.execute(
                "SELECT value FROM schema_info WHERE key = 'version'"
            )
            assert (await cur.fetchone())[0] == str(smod.SCHEMA_VERSION)

    @pytest.mark.asyncio
    async def test_schema_v16_to_v17_migration_backfills_message_index(self):
        """Upgrading a pre-v17 database indexes messages written before FTS existed."""
        await init_db()
        session = await Session.create("Legacy Search")
        message_id = await session.add_message("user", "ancient indexed phrase")

        from codeassist import session as smod

        async with smod.get_db() as db:
            await db.execute("DROP TABLE message_search")
            await db.execute(
                "INSERT OR REPLACE INTO schema_info (key, value) VALUES ('version', '16')"
            )
            await db.commit()

        await init_db()

        from codeassist.knowledge import KnowledgeBase

        results = await KnowledgeBase.fulltext_search_messages(
            session.id, "ancient indexed"
        )
        assert any(r["id"] == message_id for r in results)
        async with smod.get_db() as db:
            cur = await db.execute(
                "SELECT value FROM schema_info WHERE key = 'version'"
            )
            assert (await cur.fetchone())[0] == str(smod.SCHEMA_VERSION)


@pytest.mark.asyncio
async def test_db_path_honours_runtime_data_dir_override(tmp_path, monkeypatch):
    """A CODEASSIST_DATA_DIR override applied *after* import still moves the DB.

    Before the fix DB_PATH was frozen at import time, so an override set later
    (as a Docker entrypoint or a test might do) was ignored and the database
    landed in the default package data dir. The module now resolves it lazily via
    __getattr__.

    The autouse clean_database fixture pins DB_PATH to the test DB; drop that pin
    so the lazy resolver takes over, point the env var at a fresh temp dir, and
    confirm init_db() actually creates the database there rather than at the
    import-time/default location.
    """
    import codeassist.session as smod

    override = tmp_path / "runtime-data"
    override.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEASSIST_DATA_DIR", str(override))

    pinned = smod.__dict__.pop("DB_PATH", None)
    try:
        smod.reset_pool()
        await smod.init_db()
    finally:
        if pinned is not None:
            smod.__dict__["DB_PATH"] = pinned

    assert (override / "codeassist.db").exists(), (
        "init_db must create the database under the runtime CODEASSIST_DATA_DIR override"
    )


def test_db_path_explicit_pin_beats_lazy_resolver():
    """An explicitly-set DB_PATH module attribute takes precedence over the lazy
    __getattr__ fallback, so callers -- and the test fixture that pins the path --
    can still force a specific database."""
    from pathlib import Path

    import codeassist.session as smod

    pinned = Path("/tmp/pinned/codeassist.db")
    old = smod.__dict__.pop("DB_PATH", None)
    try:
        smod.__dict__["DB_PATH"] = pinned
        assert smod.DB_PATH == pinned  # real attribute wins; __getattr__ not consulted
        assert smod._resolve_db_path() != pinned  # the resolver itself stays pure
    finally:
        if old is not None:
            smod.__dict__["DB_PATH"] = old
        else:
            smod.__dict__.pop("DB_PATH", None)
