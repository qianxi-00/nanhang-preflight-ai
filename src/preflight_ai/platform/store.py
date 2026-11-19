from contextlib import contextmanager
from time import time

from sqlalchemy import JSON, Column, Float, MetaData, String, Table, create_engine, insert, select, update
from sqlalchemy.exc import IntegrityError


class Conflict(Exception):
    pass


class Missing(Exception):
    pass


class Store:
    def __init__(self, url):
        self.engine = create_engine(url, pool_pre_ping=True)
        metadata = MetaData()
        self.sessions = Table('sop_session_v1', metadata, Column('id', String(64), primary_key=True),
                              Column('meeting', String(256), unique=True, nullable=False),
                              Column('state', String(32), nullable=False, index=True),
                              Column('created', Float, nullable=False), Column('body', JSON, nullable=False))
        metadata.create_all(self.engine)

    def create(self, ident, meeting, body):
        try:
            with self.engine.begin() as conn:
                conn.execute(insert(self.sessions).values(id=ident, meeting=meeting, state='main', created=time(), body=body))
        except IntegrityError:
            with self.engine.connect() as conn:
                existing = conn.execute(select(self.sessions.c.id, self.sessions.c.body).where(self.sessions.c.meeting == meeting)).one()
            if existing.body['rules'] != body['rules']:
                raise Conflict('meeting already bound to a different snapshot')
            return existing.id
        return ident

    def candidates(self):
        with self.engine.connect() as conn:
            rows = conn.execute(select(self.sessions.c.id, self.sessions.c.state).where(self.sessions.c.state != 'closed').order_by(self.sessions.c.created)).all()
        return [row.id for row in sorted(rows, key=lambda row: row.state == 'closing')]

    def read(self, ident):
        with self.engine.connect() as conn:
            body = conn.scalar(select(self.sessions.c.body).where(self.sessions.c.id == ident))
            if body is None:
                raise Missing(ident)
            return body

    @contextmanager
    def edit(self, ident):
        with self.engine.begin() as conn:
            if self.engine.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            body = conn.scalar(select(self.sessions.c.body).where(self.sessions.c.id == ident).with_for_update())
            if body is None:
                raise Missing(ident)
            changed = []
            yield body, changed
            if changed:
                conn.execute(update(self.sessions).where(self.sessions.c.id == ident).values(state=body['state'], body=body))
