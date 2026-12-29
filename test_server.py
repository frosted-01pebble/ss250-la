#!/usr/bin/env python3
"""
Checks for the cache refresh. Only the network and the clock are faked.

    python3 test_server.py
"""

import os
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timezone
from unittest import mock

import server
import ssr

# Noon in Los Angeles on Dec 22
NOON = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
# 6pm in Los Angeles on Dec 22, already Dec 23 on a UTC server
EVENING = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc)


class Clock:
    now = NOON


class FakeDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        """The faked instant."""
        return Clock.now.astimezone(tz) if tz else Clock.now.replace(tzinfo=None)


class UtcDate(date):
    @classmethod
    def today(cls):
        """The date a UTC server would report."""
        return cls(Clock.now.year, Clock.now.month, Clock.now.day)


class Response:
    status_code = 200
    headers = {}

    def __init__(self, text='', data=None):
        """A page body, JSON data, or both."""
        self.text = text
        self.data = {} if data is None else data

    def json(self):
        """The canned data."""
        return self.data

    def raise_for_status(self):
        """Every faked request succeeds."""
        pass


class Venues:
    """Every venue is empty unless a test gives its URL a response."""

    def __init__(self):
        """Start with no listings anywhere."""
        self.pages = {'drafthouse.com': Response(data={'data': {}})}

    def __call__(self, url, **kwargs):
        """Answer a request in place of the network."""
        return next((page for part, page in self.pages.items() if part in url), Response())


def vista_page(title):
    """A Vista sessions page with one film tonight."""
    return Response(text=(
        '<div id="sessionsByDateConent"><div class="date">'
        '<h3 class="date-title">Tuesday 22, December</h3>'
        f'<div class="film"><h3 class="title">{title}</h3>'
        '<ul class="session-times"><li><time>8:00 PM</time></li></ul>'
        '</div></div></div>'))


class StopLoop(Exception):
    pass


class RefreshTest(unittest.TestCase):
    def setUp(self):
        """Fake the network and clock, and use a throwaway cache file."""
        self.venues = Venues()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (
            mock.patch.object(server.requests, 'get', self.venues),
            mock.patch.object(server.requests, 'post', self.venues),
            mock.patch.object(server, 'date', UtcDate),
            mock.patch.object(ssr, 'datetime', FakeDatetime),
            mock.patch.object(Clock, 'now', NOON),
            mock.patch.object(server, 'EVENTS_DISK_CACHE', os.path.join(folder.name, 'events.json')),
            mock.patch.dict(server._cache, {'data': None, 'fetched_at': 0}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_tonights_shows_are_kept_after_utc_midnight(self):
        """A show dated today in LA survives the server reaching tomorrow."""
        Clock.now = EVENING
        self.venues.pages['event_location=55'] = Response(data=[
            {'title': {'rendered': 'Vertigo'}, 'acf': {'event_hero': {'dates': 'DEC 22, 2026'}}}])

        self.assertEqual([e['date'] for e in server.fetch_ac_events()], ['2026-12-22'])

    def test_double_feature_with_added_year_is_not_listed_twice(self):
        """A cached title with a year matches its fresh, year-less copy."""
        self.venues.pages['20xhpa3yt2hhkwt4zjvfcwsaww'] = vista_page('Foo / Bar')
        server._cache['data'] = {'events': [
            {'theater': 'Vista Theatre', 'title': 'Foo (1990) / Bar', 'date': '2026-12-22', 'times': ['8:00 PM']}]}

        server._build_cache()

        self.assertEqual([e['title'] for e in server._cache['data']['events']], ['Foo / Bar'])

    def test_brain_dead_times_come_from_the_film_page(self):
        """Each date gets its own times, and an unreadable page gets none."""
        def show(day, slug):
            """One entry in the homepage's upcoming list."""
            return (f'<a class="show-link" href="https://studios.wearebraindead.com/movies/{slug}/">'
                    f'<span class="show__date">{day}</span><span class="show__title">{slug}</span></a>')

        screenings = ','.join(
            f'{{"@type":"ScreeningEvent","startDate":"{start}"}}'
            for start in ('2027-01-03T19:00:00-08:00', '2027-01-03T13:30:00-08:00', '2027-01-04T17:15:00-08:00'))
        self.venues.pages['/movies/foo/'] = Response(
            text=f'<script type="application/ld+json">{{"@graph":[{screenings}]}}</script>')
        self.venues.pages['/movies/bar/'] = Response(text='Not found')
        self.venues.pages['studios.wearebraindead.com'] = Response(text=(
            '<div data-type="upcoming-shows">'
            + show('Jan 3, 2027', 'foo') + show('Jan 4, 2027', 'foo') + show('Jan 5, 2027', 'bar') + '</div>'))

        self.assertEqual(
            {(e['title'], e['date']): e['times'] for e in server.fetch_braindead_events()},
            {('foo', '2027-01-03'): ['1:30 PM', '7:00 PM'], ('foo', '2027-01-04'): ['5:15 PM'],
             ('bar', '2027-01-05'): []})

    def test_a_failed_refresh_does_not_stop_later_ones(self):
        """The error is reported and the next refresh fills the cache."""
        bad = {'time': '2026-12-22T20:00:00Z', 'movie': {'name': 5}}
        self.venues.pages['oldtownmusichall'] = Response(data={'data': {'showingsForDate': {'data': [bad]}}})
        failures = []

        def sleep(_seconds):
            """Fix the bad page after one refresh, end the loop after two."""
            if self.venues.pages.pop('oldtownmusichall', None) is None:
                raise StopLoop

        with mock.patch.object(server.time, 'sleep', sleep), \
                mock.patch.object(threading, 'excepthook', failures.append):
            with self.assertRaises(StopLoop):
                server._refresh_loop()

        self.assertEqual([f.exc_type for f in failures], [TypeError])
        self.assertEqual(server._cache['data']['events'], [])


class CacheHeaderTest(unittest.TestCase):
    def setUp(self):
        """Answer both endpoints from memory, so nothing is fetched."""
        self.client = server.app.test_client()
        for patcher in (
            mock.patch.dict(server._ss250_cache, {'data': [], 'fetched_at': time.time()}),
            mock.patch.dict(server._cache, {'data': None, 'fetched_at': 0}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_the_weekly_film_list_is_cacheable(self):
        """The 250 films keep for a day; the hourly showtimes are never kept."""
        films = self.client.get('/api/ss250')
        showtimes = self.client.get('/api/showtimes')

        self.assertEqual(films.headers.get('Cache-Control'),
                         f'public, max-age={server.SS250_BROWSER_TTL}')
        self.assertIsNone(showtimes.headers.get('Cache-Control'))


if __name__ == '__main__':
    unittest.main()
