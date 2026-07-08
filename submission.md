# Mixtape Bug Hunt — Submission

## AI Usage

I used Claude Code throughout this project, mainly during codebase orientation and to confirm
diagnoses I'd already reached by reading the code myself — not to guess at bugs cold.

- **Codebase orientation**: I had the assistant read `app.py`, `models.py`, all of `routes/`, and
  all of `services/` and summarize each file's responsibility, then trace the "sharing a song
  notifies followers" and "adding a song to a playlist" data flows end to end. This built the
  codebase map below in a few minutes instead of me manually cross-referencing files.
- **Isolating Issue #2 (feed)**: after spotting `RECENT_THRESHOLD = timedelta(hours=24)` in
  `feed_service.py`, I asked the assistant to explain the difference between a rolling 24-hour
  window and a calendar-day boundary, which confirmed my reading that the fix needed to anchor to
  midnight rather than "hours since now."
- **Verifying Issue #3 (search duplicates) — a case where I had to course-correct**: I initially
  assumed adding `.distinct()` to the existing `outerjoin(song_tags, ...)` query would be the fix,
  matching the "outer join fans out rows per tag" pattern the README hints at. To verify, I ran the
  query directly in a Python shell (`db.session.query(Song).outerjoin(...).all()`) against the
  seeded data and found it returned only **one** row for `Crown Heights Anthem`, not three — no
  visible duplicate. Rather than trust that and move on, I checked the raw SQL underneath by
  running the equivalent query with SQLAlchemy 2.0's `select()` + `.scalars().all()` (bypassing the
  legacy `Query` object's automatic entity de-duplication) and with a raw `db.session.execute(text(...))`
  call. Both confirmed the join genuinely produces one row per tag at the SQL level (3 rows for a
  3-tag song) — the installed SQLAlchemy version's legacy `Query.all()` was silently collapsing
  duplicate primary keys before they reached `search_songs()`'s caller, masking the defect. This
  was useful for understanding *why* the existing repo tests already passed against the "buggy"
  code, but it also meant the fix couldn't be ".distinct()" cosmetically — I removed the join
  entirely since it wasn't used for filtering. The AI didn't catch this discrepancy; I found it by
  re-running the query at two different API levels and comparing row counts myself.
- **Edge case sanity-checking**: for the streak fix, I asked the assistant to explain the
  difference between the `days_since_last == 0/1/else` branches before touching the code, then
  verified by hand against the existing `tests/test_streaks.py` cases (same-day no-op, skipped-day
  reset) that removing the Sunday exclusion wouldn't change those other branches.

Where I did not use AI: choosing which fix was "smallest and targeted" for each bug, deciding
what counts as a sufficient side-effect check, and writing the regression tests — those required
actually running the code against both the old and new service implementations to confirm the
tests would have failed before and pass after.

---

## Codebase Map

**`app.py`** — Flask application factory (`create_app`). Creates the shared `SQLAlchemy` `db`
instance, registers the four blueprints (`songs`, `playlists`, `users`, `feed`), and calls
`db.create_all()` on startup. There's no separate `extensions.py` — `db` lives directly in
`app.py` and is imported back into `models.py` and every service module, which works here because
`app.py` doesn't import `models` at module scope.

**`models.py`** — all SQLAlchemy models: `User`, `Tag`, `Song`, `ListeningEvent`, `Rating`,
`Playlist`, `Notification`, plus three bare association tables (`friendships`, `song_tags`,
`playlist_entries`). Notable design choices:
- Friendships are symmetric and stored as two rows (one `(user_id, friend_id)` row per direction),
  not a directional "follow."
- There's no `PlaylistSong` model class — `playlist_entries` is a plain `db.Table` with extra
  columns (`position`, `added_by`, `added_at`) beyond the two foreign keys, and `Playlist.songs` is
  a `secondary=playlist_entries` relationship. Playlist order comes from the explicit `position`
  column, not insertion order.
- Ratings live in their own `Rating` model (one row per `(user_id, song_id)`, enforced by a unique
  constraint), not aggregated onto `Song` directly — `rate_song()` upserts into this table.

**`routes/`** — one blueprint per resource. Every route is thin: parse the request, call a service
function, format the JSON response, and translate a `ValueError` into a 4xx. No business logic
lives in routes.
- `songs.py` — search, get-by-id, rate, and record-a-listen endpoints.
- `playlists.py` — create playlist, get playlist metadata, list playlist songs, add a song.
- `users.py` — get user, get streak, list/mark-read notifications.
- `feed.py` — "friends listening now" and general activity feed.

**`services/`** — all business logic, one module per concern:
- `streak_service.py` — records a `ListeningEvent` and updates `User.listening_streak` /
  `last_listened_at` based on how many calendar days have passed since the last listen.
- `feed_service.py` — builds the "listening now" and general activity feeds from friends'
  `ListeningEvent` rows.
- `search_service.py` — title/artist search over `Song`.
- `notification_service.py` — creates `Notification` rows (for playlist adds and, after my fix,
  ratings), retrieves/marks-read notifications, and also owns `rate_song()` (rating logic and
  rating-notification logic live together here rather than in a separate ratings service).
- `playlist_service.py` — playlist creation and read-side queries (ordered song listing, playlist
  metadata, a user's playlists). The actual "add song to playlist" write path is in
  `notification_service.add_to_playlist()`, not here — a bit of a naming mismatch, since that
  function both mutates the playlist and creates the notification.

**Pattern across the codebase**: routes never touch `db` directly except two lookups in
`routes/users.py`; every mutation and every non-trivial query goes through a service function.
Services raise `ValueError` for "not found" / validation failures, which routes catch and turn
into a 404/400 — this is consistent across all four route modules.

### Data flow: rating a song triggers (or should trigger) a notification

1. `POST /songs/<song_id>/rate` hits `rate()` in `routes/songs.py`, which parses `user_id` and
   `score` from the JSON body and calls `notification_service.rate_song(user_id, song_id, score)`.
2. `rate_song()` validates the score is 1–5, looks up the `Song` and rating `User`, and either
   updates an existing `Rating` row (one per `user_id`/`song_id` pair, enforced by a unique
   constraint) or inserts a new one, then commits.
3. **Before my fix**, `rate_song()` returned here — no `Notification` row was ever created for the
   song's original sharer (`song.shared_by`), unlike the structurally identical
   `add_to_playlist()` function a few lines above it, which does call `create_notification()` after
   its mutation. This asymmetry — two "someone interacted with your song" flows, only one of which
   notifies — is the root cause of Issue #4. My fix adds the same `create_notification()` call
   (skipped when the rater is the sharer, mirroring the playlist-add self-notification guard).
4. The route returns the `Rating` as JSON; the notification, like the playlist one, is a side
   effect fetched later via `GET /users/<user_id>/notifications`.

---

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting (Sundays)

**How I reproduced it**: Ran the existing `tests/test_streaks.py::test_streak_increments_on_sunday`
test, which listens on a Saturday then a Sunday and expects the streak to go from 1 to 2. It
failed (`assert 1 == 2`) before my fix — confirming the reported behavior (a Sunday listen
following a consecutive-day listen resets the streak to 1 instead of incrementing).

**How I found the root cause**: The affected file was already named in `README.md`
(`services/streak_service.py`), so I went straight to `update_listening_streak()`. Reading it
top-down: `days_since_last == 0` → no-op, `days_since_last == 1 and today.weekday() != 6` →
increment, `else` → reset to 1. That second condition was the moment I was confident I'd found it:
`weekday()` returns `0` for Monday through `6` for Sunday, so `today.weekday() != 6` is `False`
exactly on Sundays — meaning the increment branch's condition fails on Sundays even when
`days_since_last == 1`, and execution falls through to the `else` reset branch instead.

**The root cause**: The code intends to give users a "streak freeze" on Sundays (per the
docstring's implied feature), but implemented it by *excluding* Sunday from the normal
consecutive-day increment path rather than by *protecting* the streak on a skipped day. Since the
condition sits on the `days_since_last == 1` branch (i.e., the user *did* listen on consecutive
days, nothing was skipped), any consecutive-day streak that happens to land on a Sunday is treated
as if a day had been missed, and reset to 1.

**My fix and side-effect check**: Removed the `and today.weekday() != 6` clause entirely, so
`days_since_last == 1` always increments regardless of the day of week. I re-ran the full
`tests/test_streaks.py` suite (starts-at-1, increments-on-consecutive-day, no-double-count-same-day,
resets-after-skipped-day, increments-on-sunday) — all 5 pass, confirming the same-day no-op and
the "actually skipped a day" reset path (unrelated to the weekday check) are both unaffected.

---

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it**: Wrote a standalone repro against an in-memory DB: two friends, one
`ListeningEvent` for the friend at `2026-07-06 23:00 UTC` (11pm the previous night), then froze
`datetime.now()` inside `feed_service` to `2026-07-07 09:00 UTC` (9am the next morning — a 10-hour
gap) and called `get_friends_listening_now()`. The friend showed up in the feed, matching the
reported bug exactly.

**How I found the root cause**: `README.md` pointed at `feed_service.py`. The function's docstring
says "listened to something recently"; scanning the module, `RECENT_THRESHOLD = timedelta(hours=24)`
and `cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD` were the only place "recency" is
defined. I was confident this was the cause once I noticed the cutoff is a *rolling* window
relative to the current instant, not anchored to a calendar boundary — an 11pm listen is well
within 24 hours of a 9am check the next morning, so it necessarily still passes the filter.

**The root cause**: "Today" was implemented as "within the last 24 hours," but the feature is
supposed to mean "since midnight, this calendar day." Those are only the same thing if you check
at exactly the same wall-clock time every day; any listen from yesterday evening remains inside a
rolling 24-hour window well into the following morning, and stays visible until the clock reaches
the same time-of-day it was posted — which is exactly what the reporter (nova) observed with
darius's 11pm listen still showing at 9am.

**My fix and side-effect check**: Replaced the rolling-window cutoff with
`now.replace(hour=0, minute=0, second=0, microsecond=0)` — the start of the current UTC calendar
day — and removed the now-unused `RECENT_THRESHOLD` constant. I verified both directions of the
boundary: the same 11pm-yesterday event is now correctly excluded at 9am the next day, and a
same-morning 8am event is still correctly included when checked at 9am. I also confirmed
`get_activity_feed()` (the other function in the same file) is untouched and unaffected, since it
intentionally has no recency filter at all (it's a "last N events" feed, not a "today" feed).

---

### Issue #3 — The same song keeps showing up twice in search

**How I reproduced it**: The reported bug (a 3-tag song appearing up to 3 times) did **not**
reproduce through `search_songs()` directly against the seeded data — `search_songs("Anthem")`
returned exactly one `Crown Heights Anthem`. Rather than conclude the bug didn't exist, I checked
the SQL underneath: running the equivalent query with SQLAlchemy 2.0's `select()` +
`.scalars().all()`, and with a raw `db.session.execute(text(...))` call, both returned **3** rows
for the same song — one per tag. The legacy `Query(Song).outerjoin(...).all()` API happens to
silently de-duplicate full-entity results by primary key in the installed SQLAlchemy version
(2.0.51), which is what was masking the symptom at the function boundary the tests exercise.

**How I found the root cause**: `README.md` named `search_service.py`. `search_songs()` has
exactly one join: `.outerjoin(song_tags, Song.id == song_tags.c.song_id)`. Scanning the `.filter()`
right below it, the filter only touches `Song.title` and `Song.artist` — `song_tags` is joined but
never referenced anywhere in the filter or projection. That's the moment I was confident: a join to
a many-to-many association table that isn't used for filtering serves no purpose except to fan out
one row per matching join partner — one row per tag, for a song with N tags.

**The root cause**: `search_songs()` joins `song` to `song_tags` to (apparently) support searching
or displaying tags, but tag data is actually populated separately via the `Song.tags` relationship
in `to_dict()`. The join is dead weight that multiplies each song's row count by its tag count at
the SQL level. It happened not to be visible via the legacy ORM `Query` API on this dependency
version, but it's still the actual defect — it would resurface with `.distinct()` omitted under
`select()`/`scalars()` (e.g. if the code were ever migrated to SQLAlchemy 2.0-style querying,
pagination, or `.yield_per()` streaming), and relying on undocumented ORM de-duplication behavior
to mask a bad query is not something to leave in place.

**My fix and side-effect check**: Removed the `outerjoin(song_tags, ...)` entirely, since it wasn't
used for filtering — the query now only touches the `song` table. I re-verified with the same
`select()` + `.scalars().all()` check I used to find the bug: 1 row for `Crown Heights Anthem`, no
`.distinct()` needed, because there's no longer a join to fan out on. I confirmed the `tags` field
in each result dict is untouched (`Song.to_dict()` reads `self.tags`, an independent
`lazy="subquery"` relationship, not anything from the search query), and re-ran all of
`tests/test_search.py` — all 5 pass, including the no-tags and single-tag cases.

---

### Issue #4 — I got notified for playlist adds but not for ratings

**How I reproduced it**: Called `rate_song(rater_id, song_id, score)` for a song shared by a
different user, and checked `get_notifications(sharer_id)` before and after — the count didn't
change. For comparison, calling the equivalent `add_to_playlist()` path does append a notification.

**How I found the root cause**: `README.md` pointed at `notification_service.py`. Reading the file
top-down, `add_to_playlist()` and `rate_song()` sit right next to each other and follow the same
shape (look up the song, look up the acting user, do the mutation, commit). `add_to_playlist()` has
one extra block after its mutation:
```python
if song.shared_by != added_by_user_id:
    create_notification(...)
```
`rate_song()` has no equivalent block — it commits the `Rating` and returns immediately. That
side-by-side comparison, not a search for an error, was what confirmed the root cause: this isn't
a typo or an exception being swallowed, it's a code path that was simply never written for
ratings.

**The root cause**: Notification creation isn't a shared/generic mechanism triggered by any
"interaction with a shared song" — each interaction type (playlist-add, rating) has to explicitly
call `create_notification()` itself. When ratings were implemented, that call was never added, so
saving a rating has no side effect beyond the `Rating` row itself. There's no shared hook or event
system that would have caught this by construction — the architecture requires every new
interaction type to remember to opt in to notifications individually.

**My fix and side-effect check**: Added the same `create_notification()` call used by
`add_to_playlist()`, immediately after the rating commit, guarded the same way (`if song.shared_by
!= user_id`) so rating your own shared song doesn't self-notify. I checked: (1) rating updates to
an *existing* rating (the `existing.score = score` branch) also now correctly notify, since the
call sits after both branches of the if/else; (2) self-rating produces no notification, verified
directly; (3) the unrelated `add_to_playlist()` notification path and `get_notifications()` /
`mark_as_read()` are untouched. Added `tests/test_notifications.py` covering both cases.

---

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it**: Ran the existing `tests/test_playlists.py::test_playlist_returns_all_songs`
(5 songs seeded, expects `len(songs) == 5`) — it failed with `4 == 5` before my fix. I also
confirmed the *identity* of the missing song matched the report ("always the most recently added
one") via `test_playlist_returns_songs_in_order`, which failed because `"Track 5"` (the last one
added, at the highest `position`) was missing from the result list entirely, not just
misordered.

**How I found the root cause**: `README.md` pointed at `playlist_service.py`. `get_playlist_songs()`
builds an ordered query (`.order_by(asc(playlist_entries.c.position))`) and then returns
`[song.to_dict() for song in songs[:-1]]`. That slice was the moment I was confident: the query
itself is correct — it fetches every song in the playlist in position order — but the return
statement unconditionally drops the last element of that already-correctly-ordered list, which
(since it's ascending order) is always the song with the highest `position`, i.e. the most recently
added one.

**The root cause**: `songs[:-1]` truncates the last item of any non-empty list, regardless of how
many songs are in the playlist. Since results are ordered ascending by `position`, index `-1` is
always the highest-position (most recently added) song. This exactly explains the reporter's
observation that adding a new song "frees" the previously-missing one — each new song claims the
highest position and gets dropped in its place, unhiding whatever used to be last.

**My fix and side-effect check**: Changed `songs[:-1]` to `songs`, returning the full ordered list.
I checked the empty-playlist case specifically (`songs[:-1]` on an empty list is still `[]`, so
this hadn't been the cause of any crash, but I wanted to confirm zero-song playlists still behave)
via `test_empty_playlist_returns_empty_list` — passes. I also re-ran
`test_playlist_returns_songs_in_order` to confirm ordering itself (unrelated to the slice) was
never broken — songs now come back as `["Track 1", ..., "Track 5"]` in the correct order.

---

## Regression Tests

- `tests/test_streaks.py::test_streak_increments_on_sunday` and
  `tests/test_playlists.py::test_playlist_returns_all_songs` /
  `test_playlist_returns_songs_in_order` already existed in the starter repo and failed against the
  pre-fix code (verified above) — they now pass and guard Issues #1 and #5.
- `tests/test_search.py` already existed and passes against both the pre- and post-fix code in
  this SQLAlchemy version (see the Issue #3 writeup for why); I kept it as-is since it still
  documents the intended no-duplicates behavior at the `search_songs()` boundary.
- I added `tests/test_feed.py` (Issue #2) and `tests/test_notifications.py` (Issue #4), since no
  tests previously existed for either service. I confirmed both new tests fail against the
  pre-fix `feed_service.py`/`notification_service.py` (by temporarily restoring those files from
  the `initial commit` and re-running pytest) and pass against the fixed versions.

## Commits

One commit per fix on `bugfix/mixtape`, conventional-commit format:

```
fix: stop streak from resetting on Sundays after consecutive-day listens
fix: stop dropping the most recently added song from playlist listings
fix: use calendar-day cutoff for friends-listening-now instead of rolling 24h window
fix: send a notification when a user's shared song gets rated
fix: remove song_tags join from search that produced duplicate rows
test: add regression tests for feed calendar-day cutoff and rating notifications
```
