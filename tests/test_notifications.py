"""
tests/test_notifications.py — Mixtape

Regression tests for notification creation (Issue #4).
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def sharer_and_rater(app):
    with app.app_context():
        sharer = User(username="aaliya", email="aaliya@example.com")
        rater = User(username="kenji", email="kenji@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(title="Golden Hour", artist="Solange K", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()

        yield {"sharer": sharer, "rater": rater, "song": song}


def test_rating_a_song_notifies_the_sharer(app, sharer_and_rater):
    """Rating someone else's shared song should create a notification for the sharer."""
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        rater = sharer_and_rater["rater"]
        song = sharer_and_rater["song"]

        before = get_notifications(sharer.id)
        rate_song(rater.id, song.id, 5)
        after = get_notifications(sharer.id)

        assert len(after) == len(before) + 1
        assert after[0]["type"] == "song_rated"
        assert "kenji" in after[0]["body"]


def test_rating_your_own_song_does_not_notify_yourself(app, sharer_and_rater):
    """Rating your own shared song should not create a self-notification."""
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        song = sharer_and_rater["song"]

        before = get_notifications(sharer.id)
        rate_song(sharer.id, song.id, 4)
        after = get_notifications(sharer.id)

        assert len(after) == len(before)
