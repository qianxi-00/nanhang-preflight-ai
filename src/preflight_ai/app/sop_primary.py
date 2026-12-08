"""Serve V0.8 on the established port while draining meetings created with V0.7."""
import json
from dataclasses import dataclass

from fastapi import FastAPI
from sqlalchemy import select

from preflight_ai.app.v07_api import PREFIX, create_app as protocol_app
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import Store, meetings


@dataclass(frozen=True)
class LegacyMeetings:
    ids: frozenset[str]
    app: FastAPI

    def matches(self, path, body):
        if not self.ids:
            return False
        if path in (PREFIX + '/meetings/start', PREFIX + '/transcripts'):
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                return False
            meeting_id = payload.get('meeting_id') if isinstance(payload, dict) else None
        elif path.startswith(PREFIX + '/meetings/'):
            meeting_id = path[len(PREFIX + '/meetings/'):].partition('/')[0]
        else:
            return False
        return isinstance(meeting_id, str) and meeting_id in self.ids


def create_app(settings=None):
    settings = settings or Settings()
    store = Store(settings.database_url)
    old = protocol_app(
        settings.model_copy(update={'qa_enabled': False, 'risk_interpretation_enabled': False}),
        store=store,
        protocol='0.7.0',
    )
    # After the legacy listener stops accepting writes this set can only shrink.
    protocol = meetings.c.state['protocol'].as_string()
    with store.engine.connect() as conn:
        ids = frozenset(conn.scalars(select(meetings.c.id).where(protocol.is_(None) | (protocol == '0.7.0'))))
    return protocol_app(settings, store=store, protocol='0.8.0', legacy=LegacyMeetings(ids, old))
