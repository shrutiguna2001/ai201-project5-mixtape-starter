"""
tests/test_feed.py — Mixtape

Regression tests for the "Friends Listening Now" feed logic (Issue #2).
"""

import pytest
from datetime import datetime, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
import services.feed_service as feed_service
from services.feed_service import get_friends_listening_now


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def friends(app):
    """Create two friends and a song shared by one of them."""
    with app.app_context():
        me = User(username="nova", email="nova@example.com")
        friend = User(username="darius", email="darius@example.com")
        db.session.add_all([me, friend])
        db.session.flush()

        db.session.execute(friendships.insert().values(user_id=me.id, friend_id=friend.id))
        db.session.execute(friendships.insert().values(user_id=friend.id, friend_id=me.id))

        song = Song(title="Test Song", artist="Someone", shared_by=friend.id)
        db.session.add(song)
        db.session.commit()

        yield {"me": me, "friend": friend, "song": song}


def _freeze_now(monkeypatch, frozen):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen

    monkeypatch.setattr(feed_service, "datetime", FrozenDatetime)


def test_listening_now_excludes_yesterday_evening_listen(app, friends, monkeypatch):
    """
    A friend who listened at 11pm the previous night should NOT show up as
    "listening now" the next morning, even though only ~10 hours have
    passed (within the old 24h rolling window).
    """
    with app.app_context():
        yesterday_11pm = datetime(2026, 7, 6, 23, 0, 0, tzinfo=timezone.utc)
        event = ListeningEvent(
            user_id=friends["friend"].id,
            song_id=friends["song"].id,
            listened_at=yesterday_11pm,
        )
        db.session.add(event)
        db.session.commit()

        this_morning_9am = datetime(2026, 7, 7, 9, 0, 0, tzinfo=timezone.utc)
        _freeze_now(monkeypatch, this_morning_9am)

        feed = get_friends_listening_now(friends["me"].id)
        assert feed == []


def test_listening_now_includes_todays_listen(app, friends, monkeypatch):
    """A friend who listened earlier today should still show up as listening now."""
    with app.app_context():
        today_8am = datetime(2026, 7, 7, 8, 0, 0, tzinfo=timezone.utc)
        event = ListeningEvent(
            user_id=friends["friend"].id,
            song_id=friends["song"].id,
            listened_at=today_8am,
        )
        db.session.add(event)
        db.session.commit()

        this_morning_9am = datetime(2026, 7, 7, 9, 0, 0, tzinfo=timezone.utc)
        _freeze_now(monkeypatch, this_morning_9am)

        feed = get_friends_listening_now(friends["me"].id)
        assert len(feed) == 1
        assert feed[0]["friend"]["username"] == "darius"
