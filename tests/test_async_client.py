import io
import json
import logging
import threading
import unittest
import urllib.error

from bfl_sdk.client import API_KEY_HEADER, BFLClient
from bfl_sdk.config import BFLConfig

TEST_URL = 'http://127.0.0.1:8000/api/ingest/incidents/'
TEST_KEY = 'bfl_pk_12345678_' + 'A' * 43


class AsyncClientTests(unittest.TestCase):
    def test_sync_mode_creates_no_worker_thread(self):
        client = BFLClient(
            BFLConfig(url=TEST_URL, api_key=TEST_KEY, delivery_mode='sync'),
            transport=lambda *args: 201,
        )
        result = client.report(RuntimeError('sync boom'), method='GET', route='api/a/')
        self.assertTrue(result.sent)
        self.assertEqual(result.status_code, 201)
        self.assertIsNone(client._worker)
        self.assertIsNone(client._queue)

    def test_async_mode_starts_worker_lazily_and_delivers_safely(self):
        delivered = []
        done_event = threading.Event()

        def fake_transport(url, body_bytes, headers, timeout):
            delivered.append((url, body_bytes, headers, timeout))
            done_event.set()
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                timeout=1.5,
                delivery_mode='async',
                max_queue_size=10,
            ),
            transport=fake_transport,
        )
        # Worker must NOT start at client construction time.
        self.assertIsNone(client._worker)

        try:
            result = client.report(
                ValueError('Payment error (api_key=sk_test_fake_123).'),
                method='POST',
                route='api/orders/<int:pk>/charge/',
            )
            self.assertFalse(result.sent)
            self.assertEqual(result.reason, 'queued')
            self.assertIsNotNone(client._worker)
            self.assertTrue(client._worker.daemon)
            self.assertTrue(done_event.wait(timeout=2.0))
        finally:
            client.shutdown(timeout=2.0)

        self.assertEqual(len(delivered), 1)
        url, body_bytes, headers, timeout = delivered[0]
        self.assertEqual(url, TEST_URL)
        self.assertEqual(timeout, 1.5)
        self.assertEqual(headers[API_KEY_HEADER], TEST_KEY)
        payload = json.loads(body_bytes.decode('utf-8'))
        self.assertEqual(payload['exception_message'], 'Payment error (api_key=[REDACTED]).')
        self.assertNotIn(TEST_KEY, body_bytes.decode('utf-8'))

    def test_queue_full_drops_safely_without_blocking(self):
        started = threading.Event()
        release = threading.Event()

        def blocking_transport(*args):
            started.set()
            release.wait(timeout=2.0)
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=1,
            ),
            transport=blocking_transport,
        )
        try:
            first = client.report(RuntimeError('first'), method='GET', route='api/1/')
            self.assertEqual(first.reason, 'queued')
            self.assertTrue(started.wait(timeout=2.0))

            # Queue capacity is 1: fills the queue while worker is blocked on first.
            second = client.report(RuntimeError('second'), method='GET', route='api/2/')
            self.assertEqual(second.reason, 'queued')

            # Third must drop immediately without blocking and without leaking secrets.
            with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
                third = client.report(
                    RuntimeError(f'drop_secret {TEST_KEY}'),
                    method='GET',
                    route='api/3/',
                )
            self.assertFalse(third.sent)
            self.assertEqual(third.reason, 'queue_full')
            log_output = '\n'.join(cm.output)
            self.assertNotIn(TEST_KEY, log_output)
            self.assertNotIn('drop_secret', log_output)
        finally:
            release.set()
            client.shutdown(timeout=2.0)

    def test_worker_failures_do_not_terminate_worker_or_leak_secrets(self):
        attempts = []
        second_done = threading.Event()

        def flaky_transport(*args):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    TEST_URL,
                    503,
                    f'upstream secret {TEST_KEY}',
                    {},
                    io.BytesIO(b''),
                )
            if len(attempts) == 2:
                raise RuntimeError(f'unexpected worker crash {TEST_KEY}')
            second_done.set()
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=5,
            ),
            transport=flaky_transport,
        )
        try:
            with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
                client.report(RuntimeError('raw_msg_1'), method='GET', route='api/1/')
                client.report(RuntimeError('raw_msg_2'), method='GET', route='api/2/')
                client.report(RuntimeError('raw_msg_3'), method='GET', route='api/3/')
                self.assertTrue(second_done.wait(timeout=2.0))
        finally:
            client.shutdown(timeout=2.0)

        self.assertEqual(attempts, [1, 2, 3])
        log_output = '\n'.join(cm.output)
        self.assertNotIn(TEST_KEY, log_output)
        self.assertNotIn('raw_msg_1', log_output)
        self.assertNotIn('raw_msg_2', log_output)
        self.assertNotIn('upstream secret', log_output)

    def test_shutdown_prevents_new_reports_and_is_idempotent(self):
        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=4,
            ),
            transport=lambda *args: 201,
        )
        client.shutdown(timeout=1.0)
        client.shutdown(timeout=1.0)
        after = client.report(RuntimeError('after stop'), method='GET', route='api/x/')
        self.assertFalse(after.sent)
        self.assertEqual(after.reason, 'shutting_down')
        self.assertIsNone(client._worker)

    def test_full_queue_drains_and_worker_terminates_on_shutdown(self):
        started = threading.Event()
        release = threading.Event()
        delivered_routes = []

        def controlled_transport(url, body_bytes, headers, timeout):
            payload = json.loads(body_bytes.decode('utf-8'))
            delivered_routes.append(payload['route'])
            if payload['route'] == 'api/1/':
                started.set()
                release.wait(timeout=2.0)
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=1,
            ),
            transport=controlled_transport,
        )
        first = client.report(RuntimeError('first'), method='GET', route='api/1/')
        self.assertEqual(first.reason, 'queued')
        self.assertTrue(started.wait(timeout=2.0))

        # Fill queue to capacity while worker is busy with first report.
        second = client.report(RuntimeError('second'), method='GET', route='api/2/')
        self.assertEqual(second.reason, 'queued')

        # Start shutdown in a separate thread while queue is completely full.
        shutdown_done = threading.Event()

        def do_shutdown():
            client.shutdown(timeout=2.0)
            shutdown_done.set()

        shutdown_thread = threading.Thread(target=do_shutdown)
        shutdown_thread.start()

        # Once shutdown acquires the lock, any new report must be rejected immediately.
        rejected = threading.Event()
        with client._cond:
            client._stopping = True
        late = client.report(RuntimeError('late'), method='GET', route='api/late/')
        if late.reason == 'shutting_down':
            rejected.set()
        self.assertTrue(rejected.is_set())

        release.set()
        self.assertTrue(shutdown_done.wait(timeout=2.0))
        shutdown_thread.join(timeout=2.0)

        self.assertEqual(delivered_routes, ['api/1/', 'api/2/'])
        self.assertFalse(client._worker.is_alive())

        # Repeated shutdown after worker exit is a safe no-op.
        client.shutdown(timeout=0.5)
        self.assertFalse(client._worker.is_alive())

    def test_blocked_worker_shutdown_timeout_abandons_pending_and_stops_worker(self):
        started = threading.Event()
        release = threading.Event()
        delivered_routes = []

        def blocked_transport(url, body_bytes, headers, timeout):
            payload = json.loads(body_bytes.decode('utf-8'))
            delivered_routes.append(payload['route'])
            started.set()
            release.wait(timeout=2.0)
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=2,
            ),
            transport=blocked_transport,
        )
        client.report(RuntimeError('first'), method='GET', route='api/1/')
        self.assertTrue(started.wait(timeout=2.0))
        client.report(RuntimeError('second'), method='GET', route='api/2/')
        client.report(RuntimeError('third'), method='GET', route='api/3/')

        with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
            # Tiny timeout forces shutdown to abandon pending queued items without blocking.
            client.shutdown(timeout=0.05)

        self.assertTrue(client._abandon_pending)
        self.assertEqual(len(client._queue), 0)
        self.assertIn('abandoned 2 pending', '\n'.join(cm.output))

        # Unblock the in-flight request; worker must exit without sending abandoned items.
        release.set()
        client._worker.join(timeout=2.0)
        self.assertFalse(client._worker.is_alive())
        self.assertEqual(delivered_routes, ['api/1/'])

        # Reports after shutdown remain rejected and cannot restart the worker.
        after = client.report(RuntimeError('after'), method='GET', route='api/after/')
        self.assertFalse(after.sent)
        self.assertEqual(after.reason, 'shutting_down')
        self.assertFalse(client._worker.is_alive())

    def test_enqueue_cannot_race_past_shutdown(self):
        started = threading.Event()
        release = threading.Event()
        enqueue_entered = threading.Event()
        proceed_enqueue = threading.Event()
        delivered_routes = []

        def slow_transport(url, body_bytes, headers, timeout):
            payload = json.loads(body_bytes.decode('utf-8'))
            delivered_routes.append(payload['route'])
            started.set()
            release.wait(timeout=2.0)
            return 201

        client = BFLClient(
            BFLConfig(
                url=TEST_URL,
                api_key=TEST_KEY,
                delivery_mode='async',
                max_queue_size=4,
            ),
            transport=slow_transport,
        )
        client.report(RuntimeError('first'), method='GET', route='api/1/')
        self.assertTrue(started.wait(timeout=2.0))

        # Pause a thread right before _enqueue() attempts to acquire the Condition lock,
        # ensuring shutdown() acquires the lock first and sets _stopping = True.
        result_holder = []

        def delayed_enqueue():
            enqueue_entered.set()
            proceed_enqueue.wait(timeout=2.0)
            result_holder.append(
                client.report(RuntimeError('raced'), method='GET', route='api/raced/')
            )

        t = threading.Thread(target=delayed_enqueue)
        t.start()
        self.assertTrue(enqueue_entered.wait(timeout=2.0))

        # Shutdown completes while delayed_enqueue is paused before _enqueue().
        release.set()
        client.shutdown(timeout=2.0)
        self.assertFalse(client._worker.is_alive())

        # Let delayed_enqueue proceed; it must observe _stopping and return shutting_down.
        proceed_enqueue.set()
        t.join(timeout=2.0)

        self.assertEqual(len(result_holder), 1)
        self.assertFalse(result_holder[0].sent)
        self.assertEqual(result_holder[0].reason, 'shutting_down')
        self.assertEqual(delivered_routes, ['api/1/'])
        self.assertFalse(client._worker.is_alive())
