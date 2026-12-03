"""Concurrency core: anchor-row locking, late-arrival rejection, real thread contention."""

import threading

import pytest
from django.db import connection, connections

from django_audit_trail import AuditTrailActionForbidden, AuditTrailError, audit_trail_event
from django_audit_trail.context import _active_event
from tests.models import Article, ArticleState

REPEATS = 5


def _create_article(user):
    with audit_trail_event(user=user):
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()
    return article.pk


def _run_contended(workers):
    """Run workers behind a barrier; return one outcome ('ok' or the exception) per worker.

    Threads use their own thread-local Django connection, closed in a finally.
    """
    outcomes = [None] * len(workers)
    barrier = threading.Barrier(len(workers))

    def run(index, worker):
        try:
            barrier.wait(timeout=30)
            worker()
            outcomes[index] = "ok"
        except Exception as exc:  # noqa: BLE001 - surfaced to the main thread
            outcomes[index] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(index, worker)) for index, worker in enumerate(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert all(not thread.is_alive() for thread in threads)
    return outcomes


def _active_state_count(pk):
    return ArticleState.objects.filter(anchor_id=pk, revoked_event__isnull=True).count()


@pytest.mark.django_db
def test_late_arrival_write_is_rejected(alice):
    # A writer whose event predates the current state is rejected even when
    # the instance's snapshot matches the current state.
    with audit_trail_event(user=alice) as n_event:
        article = Article()
        article.title = "T"
        article.body = "B"
        article.save()

    # A later, empty event M > N; forge the state row's provenance to M.
    with audit_trail_event(user=alice) as m_event:
        pass
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE tests_articlestate SET created_event_id = %s WHERE anchor_id = %s",
            [m_event.pk, article.pk],
        )

    view = Article.objects.get(pk=article.pk)
    assert view.title  # resolve the state: _snapshot_event_id becomes m_event.pk

    with audit_trail_event(user=alice):
        # Test-only private access: pretend the active writer event is the old N.
        token = _active_event.set(n_event)
        try:
            view.body = "late"
            with pytest.raises(AuditTrailError, match=f"{n_event.pk}.*{m_event.pk}"):
                view.save()
        finally:
            _active_event.reset(token)

    fresh = Article.objects.get(pk=article.pk)
    assert (fresh.title, fresh.body) == ("T", "B")
    assert _active_state_count(article.pk) == 1


@pytest.mark.django_db
def test_save_base_is_forbidden(alice):
    pk = _create_article(alice)
    fetched = Article.objects.get(pk=pk)
    with pytest.raises(AuditTrailActionForbidden, match="save_base"):
        fetched.save_base()


@pytest.mark.django_db(transaction=True)
def test_concurrent_updates_lose_no_writes(alice, bob):
    for _ in range(REPEATS):
        pk = _create_article(alice)

        def make_updater(user, field, value, pk=pk):
            def updater():
                with audit_trail_event(user=user):
                    view = Article.objects.get(pk=pk)
                    setattr(view, field, value)
                    view.save()

            return updater

        outcomes = _run_contended([make_updater(alice, "title", "A-title"), make_updater(bob, "body", "B-body")])
        winners = [outcome == "ok" for outcome in outcomes]
        # Two legal interleavings: a true race (one stale rejection), or full
        # serialization where the second reader fetches after the first commit.
        assert winners.count(True) in (1, 2)

        fresh = Article.objects.get(pk=pk)
        if all(winners):
            # Serialized: the second writer read the first writer's row, so both changes land.
            assert (fresh.title, fresh.body) == ("A-title", "B-body")
        else:
            loser = 1 - winners.index(True)
            assert isinstance(outcomes[loser], AuditTrailError)
            assert "stale" in str(outcomes[loser])
            # Only the winner's change lands; the other field keeps its pre-race value.
            title, body = "T", "B"
            if winners[0]:
                title = "A-title"
            else:
                body = "B-body"
            assert (fresh.title, fresh.body) == (title, body)
        assert _active_state_count(pk) == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_update_vs_delete_stays_consistent(alice, bob):
    for _ in range(REPEATS):
        pk = _create_article(alice)

        # Fetch via all_objects: a row hidden by an earlier delete must not turn
        # into DoesNotExist here; visibility is tested elsewhere.
        def updater(pk=pk):
            with audit_trail_event(user=alice):
                view = Article.all_objects.get(pk=pk)
                view.title = "U"
                view.save()

        def deleter(pk=pk):
            with audit_trail_event(user=bob):
                view = Article.all_objects.get(pk=pk)
                view.delete()

        outcomes = _run_contended([updater, deleter])
        fresh = Article.all_objects.get(pk=pk)
        assert _active_state_count(pk) == 1
        row = ArticleState.objects.filter(anchor_id=pk, revoked_event__isnull=True).get()
        if fresh.revoked_event_id is not None:
            assert outcomes[1] == "ok"
            if isinstance(outcomes[0], Exception):
                # Deleter won the race: the update hit the revoked anchor, originals survive.
                assert isinstance(outcomes[0], AuditTrailActionForbidden)
                assert (row.title, row.body) == ("T", "B")
            else:
                # Updater committed first and the delete event was also current.
                assert (row.title, row.body) == ("U", "B")
        else:
            # The delete opened an older event than the committed update: late arrival.
            assert outcomes[0] == "ok"
            assert isinstance(outcomes[1], AuditTrailError)
            assert "predates the current state" in str(outcomes[1])
            assert (row.title, row.body) == ("U", "B")


@pytest.mark.django_db(transaction=True)
def test_concurrent_deletes_exactly_one_revokes(alice, bob):
    for _ in range(REPEATS):
        pk = _create_article(alice)
        results = [None, None]
        events = [None, None]

        def make_deleter(user, index, pk=pk, results=results, events=events):
            def deleter():
                # all_objects: a row revoked by the other thread must stay fetchable here.
                with audit_trail_event(user=user) as event:
                    view = Article.all_objects.get(pk=pk)
                    results[index] = view.delete()
                events[index] = event.pk

            return deleter

        outcomes = _run_contended([make_deleter(alice, 0), make_deleter(bob, 1)])
        assert outcomes == ["ok", "ok"]
        assert sorted(result[0] for result in results) == [0, 1]
        winner = results.index((1, {Article: 1}))
        assert results[1 - winner] == (0, {})
        fresh = Article.all_objects.get(pk=pk)
        assert fresh.revoked_event_id == events[winner]
        assert _active_state_count(pk) == 1
